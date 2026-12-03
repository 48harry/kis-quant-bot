"""
뉴스 스탠스 순수 로직 - 스탠스 파일 형식(pydantic v2)·검증, 사건 세기 계산, 변환표·자산배분 비중 조정
(KIS 호출·파일 I/O 없음).

Claude Code 가 사건 단위로 정성 평가한 뉴스(`config/news_stance.json`)를 봇과 `scripts/news_stance.py` 가 같은 코드로
검증한다. 하나라도 규칙을 어기면 파일 전체가 무효이고(`StanceError`), 호출부는 중립(스탠스 없음)으로 돌아간다.
설계: docs/superpowers/specs/2026-10-22-news-stance-design.md §2 (형식)·§3 (세기 계산)·§4 (변환표)·§5-3 (비중 조정).
뉴스 스탠스는 자산배분 전용이다 - 초단타 배율·막힘(설계 §6)은 2026-10-29 에 그날 시세로 정하는 시장 스탠스
(`strategies/market_stance.py`)로 바뀌었다 (MEMORY §3-9).

세기 계산 (`weekdays_after`·`decay`·`event_strength`·`factor_intensities`)
    사건 세기 = 심각성 × 전개 × 이미반영 × 감쇠(나이). 나이는 `last_assessed` 다음 평일부터 오늘까지의 평일 수이고,
    주말에 한 평가는 월요일로 친다. 요인 세기는 사건 세기를 요인별로 방향을 곱해 더하고 ±2.5 로 자른다.
변환표·비중 조정 (`TILT_TABLE`·`SAT_TABLE`·`adjust_weights`·`check_adjusted`·`stance_weights`)
    요인 세기 1당 몇 %p 를 어느 종목에 옮길지는 코드의 표가 정한다. 기존 종목은 기본 비중에서 ±한도까지 기울이고,
    위성 종목(원유·방산·채권·달러 ETF)은 0 이상으로만 들고, 돈은 현금과 줄인 몫에서만 마련한다(레버리지 없음).
    호출부는 `stance_weights`(조정 → 검사 → 실패면 기본 비중) 하나로 쓴다.
비유한 값
    요인 세기가 NaN·±inf 이면 0 으로 본다 (조정 비중이 NaN 이 되어 한도 비교가 거짓이 되는 것을 막는다).

시각
    파일의 시각은 시간대 포함 ISO 문자열(오프셋 아무거나, `Z` 허용). 읽자마자 서울 시각(`SEOUL`)으로 바꿔 둔다.
    시간대가 없으면 서울 시각인지 알 수 없어 거부한다.
평가 대상 거래일
    `assessed_for(t)`: 서울 평일 15:30 전이면 그 날짜, 평일 15:30 이후이거나 주말이면 다음 평일. 사건의 `last_assessed` 상한이다.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated, Any, Dict, List, Literal, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, StrictInt, StringConstraints, ValidationError,
    field_validator, model_validator,
)

# 한국은 서머타임이 없어 UTC+9 고정 오프셋이면 충분하다 (Windows 에서 zoneinfo/tzdata 에 기대지 않는다)
SEOUL = timezone(timedelta(hours=9), "KST")

# 15:30 정규장 마감 - 이 시각 이후의 평가는 다음 거래일 세션용이다
ASSESS_CUTOFF = time(15, 30)
# 작성 시각(created_at)이 지금보다 이만큼까지는 앞서도 허용 (PC 시계 오차)
FUTURE_SLACK = timedelta(minutes=5)

MAX_EVENTS = 20
MAX_EVIDENCE = 10
MAX_TITLE = 200
MAX_TEXT = 500
# 사용자가 직접 입력한 뉴스의 근거 출처 - 이 출처만 url 없이 인정한다
USER_SOURCE = "user"

FACTORS: Tuple[str, ...] = ("geopolitics", "oil", "us_market", "rates", "krw", "korea")
FACTOR_LABELS: Dict[str, str] = {
    "geopolitics": "지정학", "oil": "유가", "us_market": "미국 증시", "rates": "금리", "krw": "원/달러", "korea": "한국",
}

# 등급 가중치 (설계 §3) - 키가 곧 파일에 쓸 수 있는 등급 값이다
SEVERITY_W: Dict[str, float] = {"low": 0.5, "medium": 1.0, "high": 1.5, "extreme": 2.0}
OUTLOOK_W: Dict[str, float] = {"easing": 0.7, "uncertain": 1.0, "escalating": 1.3}
PRICED_W: Dict[str, float] = {"priced": 0.5, "partial": 0.8, "not_yet": 1.0}
PERSIST_W: Dict[str, float] = {"day": 0.3, "days": 0.7, "weeks": 1.0, "long": 1.2}

# 화면에 보일 한국어 라벨 (평가 이름 → 등급 값 → 라벨)
GRADE_LABELS: Dict[str, Dict[str, str]] = {
    "severity": {"low": "낮음", "medium": "보통", "high": "높음", "extreme": "극단"},
    "persistence": {"day": "하루", "days": "며칠", "weeks": "수주", "long": "장기(구조적)"},
    "outlook": {"easing": "진정", "uncertain": "불확실", "escalating": "확대 우려"},
    "priced_in": {"priced": "이미 반영", "partial": "일부", "not_yet": "아직"},
}

# 사건의 평가 항목 → 허용 등급(가중치 표의 키)
_GRADE_WEIGHTS: Dict[str, Dict[str, float]] = {
    "severity": SEVERITY_W, "persistence": PERSIST_W, "outlook": OUTLOOK_W, "priced_in": PRICED_W,
}


class StanceError(ValueError):
    """스탠스 초안·파일이 형식이나 규칙을 어겼다 - 메시지는 어느 항목이 왜 틀렸는지 알려 주는 한국어 문장."""


def _require_aware(value: datetime, what: str = "시각") -> datetime:
    """시간대가 있는 시각만 통과시킨다.

    Args:
        value: 검사할 시각.
        what: 오류 문구에 쓸 이름.

    Returns:
        value 그대로.

    Raises:
        ValueError: 시간대(오프셋)가 없을 때 - 서울 시각인지 알 수 없어 받지 않는다.
    """
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{what}에 시간대(오프셋)가 없습니다 - 예: 2026-10-23T09:14:05+09:00 또는 2026-10-23T00:14:05Z")
    return value


def _iso_string_only(value: Any) -> Any:
    """시각 필드는 ISO 문자열(또는 datetime)만 받는다 - 숫자(유닉스 시각)·불리언은 거부.

    Args:
        value: 파일에서 읽은 원래 값.

    Returns:
        value 그대로.

    Raises:
        ValueError: 문자열도 datetime 도 아닐 때.
    """
    if isinstance(value, (str, datetime)):
        return value
    raise ValueError("시각은 시간대가 포함된 ISO 형식 문자열이어야 합니다")


def _to_seoul(value: datetime) -> datetime:
    """시간대 있는 시각을 서울 시각으로 바꾼다 (시간대가 없으면 거부).

    Args:
        value: 파싱된 시각.

    Returns:
        같은 순간의 서울 시각.
    """
    return _require_aware(value).astimezone(SEOUL)


def _is_http_url(url: str) -> bool:
    """http(s) 주소인지 본다 (호스트 필수).

    Args:
        url: 검사할 주소.

    Returns:
        http 또는 https 이고 호스트가 있으면 True.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:  # 예: 닫히지 않은 IPv6 괄호
        return False
    return parts.scheme in ("http", "https") and bool(host)


SeoulTime = Annotated[datetime, BeforeValidator(_iso_string_only), AfterValidator(_to_seoul)]
# 앞뒤 공백을 떼고 비어 있지 않아야 하는 글 (id·출처)
NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
# 제목 (비어 있지 않음, 200자까지)
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_TITLE)]
# 등급 이유 (비어 있지 않음, 500자까지)
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_TEXT)]
# 요약 (500자까지, 빈 문자열 허용 - 뉴스가 없는 날)
Summary = Annotated[str, StringConstraints(max_length=MAX_TEXT)]


class Evidence(BaseModel):
    """사건의 근거 기사 1건.

    Attributes:
        title: 기사 제목.
        source: 출처 (예: Reuters). `user` 는 사용자가 직접 입력한 뉴스.
        url: 기사 주소 (http/https). `source == "user"` 일 때만 없어도 된다.
        published_at: 기사 발행 시각 (서울 시각으로 저장, 모르면 None).
    """

    model_config = ConfigDict(extra="forbid")

    title: Title
    source: NonEmpty
    url: Optional[str] = None
    published_at: Optional[SeoulTime] = None

    @model_validator(mode="after")
    def _check_url(self) -> Evidence:
        """url 규칙: 사용자 입력이 아니면 http(s) 주소 필수, 있으면 항상 http(s) 이어야 한다.

        Returns:
            검증된 자기 자신.

        Raises:
            ValueError: url 이 없거나 http(s) 가 아닐 때.
        """
        if self.url is None:
            if self.source != USER_SOURCE:
                raise ValueError(f"url 이 필요합니다 (출처가 {USER_SOURCE!r} 일 때만 생략 가능)")
        elif not _is_http_url(self.url):
            raise ValueError(f"url 은 http:// 또는 https:// 주소여야 합니다: {self.url[:80]!r}")
        return self


class Assessment(BaseModel):
    """사건에 대한 정성 평가 1항목 (등급 + 이유).

    Attributes:
        grade: 등급 값 (허용 값은 평가 항목마다 다르다 - `Event` 가 검사한다).
        why: 그렇게 평가한 이유 (비어 있지 않음).
    """

    model_config = ConfigDict(extra="forbid")

    grade: str
    why: Reason


class Event(BaseModel):
    """뉴스 사건 1건과 그 정성 평가.

    Attributes:
        id: 사건 식별자 (스탠스 안에서 유일, 재평가 때 같은 id 를 이어 쓴다).
        title: 사건 제목.
        summary: 사건 요약.
        first_seen: 처음 본 날.
        last_assessed: 마지막으로 평가한 날 (평가 대상 거래일, `first_seen` 이상).
        status: active(진행 중) 또는 resolved(종료 - 세기 0).
        factors: 영향을 주는 요인 → 방향(+1/-1), 1개 이상.
        severity: 심각성 평가.
        persistence: 지속성 평가.
        outlook: 앞으로의 전개 평가.
        priced_in: 이미 시장에 반영된 정도 평가.
        evidence: 근거 기사 (active 사건은 1개 이상, 최대 10개).
    """

    model_config = ConfigDict(extra="forbid")

    id: NonEmpty
    title: Title
    summary: Summary
    first_seen: date
    last_assessed: date
    status: Literal["active", "resolved"]
    factors: Dict[str, StrictInt]
    severity: Assessment
    persistence: Assessment
    outlook: Assessment
    priced_in: Assessment
    evidence: List[Evidence] = Field(default_factory=list, max_length=MAX_EVIDENCE)

    @field_validator("factors")
    @classmethod
    def _check_factors(cls, value: Dict[str, int]) -> Dict[str, int]:
        """요인은 6개 고정 키 중에서, 값은 +1 또는 -1, 1개 이상.

        Args:
            value: 요인 → 방향.

        Returns:
            검증된 값 그대로.

        Raises:
            ValueError: 비었거나, 모르는 요인이거나, 값이 +1/-1 이 아닐 때.
        """
        if not value:
            raise ValueError("요인이 1개 이상 필요합니다")
        unknown = [k for k in value if k not in FACTORS]
        if unknown:
            raise ValueError(f"모르는 요인: {', '.join(map(repr, unknown))} (허용: {', '.join(FACTORS)})")
        bad = [f"{k}={v}" for k, v in value.items() if v not in (1, -1)]
        if bad:
            raise ValueError(f"방향은 +1 또는 -1 이어야 합니다: {', '.join(bad)}")
        return value

    @model_validator(mode="after")
    def _check_event(self) -> Event:
        """등급 값이 평가 항목마다 허용된 값인지, 날짜 순서·근거 개수가 맞는지 본다.

        Returns:
            검증된 자기 자신.

        Raises:
            ValueError: 허용 밖 등급, first_seen > last_assessed, 근거 없는 active 사건.
        """
        for name, weights in _GRADE_WEIGHTS.items():
            grade = getattr(self, name).grade
            if grade not in weights:
                raise ValueError(f"{name}.grade 는 {', '.join(weights)} 중 하나여야 합니다: {grade!r}")
        if self.first_seen > self.last_assessed:
            raise ValueError(f"first_seen({self.first_seen}) 이 last_assessed({self.last_assessed}) 보다 늦습니다")
        if self.status == "active" and not self.evidence:
            raise ValueError("진행 중(active) 사건은 evidence(근거)가 1개 이상 필요합니다")
        return self


class Window(BaseModel):
    """이번 스탠스가 훑은 뉴스의 시간 범위.

    Attributes:
        start: 시작 시각 (서울).
        end: 끝 시각 (서울, start 이상).
    """

    model_config = ConfigDict(extra="forbid")

    start: SeoulTime
    end: SeoulTime

    @model_validator(mode="after")
    def _check_order(self) -> Window:
        """start ≤ end.

        Returns:
            검증된 자기 자신.

        Raises:
            ValueError: start 가 end 보다 늦을 때.
        """
        if self.start > self.end:
            raise ValueError(
                f"window.start({self.start:%Y-%m-%d %H:%M}) 가 window.end({self.end:%Y-%m-%d %H:%M}) 보다 늦습니다")
        return self


class Stance(BaseModel):
    """스탠스 파일 하나 (`version: 1`).

    Attributes:
        version: 형식 버전 (1 만 허용).
        created_at: 작성 시각 (서울).
        source: scheduled(예약 작업) 또는 manual(`/news` 직접 실행).
        window: 훑은 뉴스의 시간 범위 (window.end ≤ created_at).
        summary: 전체 한 줄 요약 (빈 문자열 허용).
        events: 사건들 (최대 20개, id 중복 금지).
    """

    model_config = ConfigDict(extra="forbid")

    version: Literal[1]
    created_at: SeoulTime
    source: Literal["scheduled", "manual"]
    window: Window
    summary: Summary
    events: List[Event] = Field(max_length=MAX_EVENTS)

    @field_validator("version", mode="before")
    @classmethod
    def _version_is_plain_int(cls, value: Any) -> Any:
        """version 은 정수 1 만 - `true`·`1.0` 이 Literal[1] 검사를 통과하지 않게 막는다.

        Args:
            value: 파일에서 읽은 원래 값.

        Returns:
            value 그대로.

        Raises:
            ValueError: 정수가 아닐 때.
        """
        if type(value) is not int:
            raise ValueError("version 은 정수 1 이어야 합니다")
        return value

    @model_validator(mode="after")
    def _check_stance(self) -> Stance:
        """window.end ≤ created_at, 사건 id 유일, 모든 사건의 last_assessed ≤ assessed_for(created_at).

        Returns:
            검증된 자기 자신.

        Raises:
            ValueError: 위 규칙을 어길 때.
        """
        if self.window.end > self.created_at:
            raise ValueError(
                f"window.end({self.window.end:%Y-%m-%d %H:%M}) 가 "
                f"created_at({self.created_at:%Y-%m-%d %H:%M}) 보다 늦습니다")
        ids = [e.id for e in self.events]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ValueError(f"events 에 id 가 중복됩니다: {', '.join(map(repr, dupes))}")
        limit = assessed_for(self.created_at)
        for i, event in enumerate(self.events):
            if event.last_assessed > limit:
                raise ValueError(
                    f"events[{i}].last_assessed({event.last_assessed}) 가 평가 대상 거래일({limit}) 보다 뒤입니다")
        return self


def assessed_for(t: datetime) -> date:
    """t 시점에 한 평가가 대상으로 삼는 거래일.

    서울 평일 15:30 전이면 그 날짜, 평일 15:30 이후이거나 주말이면 다음 평일이다
    (저녁·늦은 실행의 평가는 다음 세션용, 주말 평가는 월요일 세션용). 휴장일은 모른다(주말만 건너뛴다).

    Args:
        t: 평가한 시각 (시간대 필수, 어느 시간대든 서울로 바꿔 본다).

    Returns:
        평가 대상 거래일.

    Raises:
        ValueError: t 에 시간대가 없을 때.
    """
    local = _require_aware(t, "t").astimezone(SEOUL)
    if local.weekday() < 5 and local.time() < ASSESS_CUTOFF:
        return local.date()
    day = local.date() + timedelta(days=1)
    while day.weekday() >= 5:  # 토·일은 건너뛴다
        day += timedelta(days=1)
    return day


# 자주 만나는 pydantic 오류 유형의 한국어 풀이 (나머지는 pydantic 영어 문구를 그대로 쓴다)
_ERROR_TEXT: Dict[str, str] = {
    "missing": "필수 항목이 없습니다",
    "extra_forbidden": "알 수 없는 항목입니다",
    "string_type": "문자열이어야 합니다",
    "int_type": "정수여야 합니다",
    "list_type": "배열이어야 합니다",
    "dict_type": "객체여야 합니다",
    "model_type": "객체여야 합니다",
    "model_attributes_type": "객체여야 합니다",
    "date_type": "날짜(YYYY-MM-DD)여야 합니다",
    "date_parsing": "날짜(YYYY-MM-DD)를 읽을 수 없습니다",
    "date_from_datetime_parsing": "날짜(YYYY-MM-DD)를 읽을 수 없습니다",
    "date_from_datetime_inexact": "날짜(YYYY-MM-DD)여야 합니다 (시각이 붙어 있음)",
    "datetime_type": "시간대가 포함된 ISO 형식 시각이어야 합니다",
    "datetime_parsing": "ISO 형식 시각을 읽을 수 없습니다",
    "datetime_from_date_parsing": "ISO 형식 시각을 읽을 수 없습니다",
}


def _loc_text(loc: Sequence[Any]) -> str:
    """pydantic 오류 위치를 `events[0].factors` 꼴로 쓴다 (최상위는 빈 문자열).

    Args:
        loc: 오류 위치 튜플 (키는 문자열, 배열 위치는 정수).

    Returns:
        사람이 읽는 위치 문자열.
    """
    out = ""
    for part in loc:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out += f".{part}" if out else str(part)
    return out


def _error_text(err: Mapping[str, Any]) -> str:
    """pydantic 오류 1건을 한국어 문구로 풀어 쓴다.

    Args:
        err: `ValidationError.errors()` 의 한 항목.

    Returns:
        오류 이유 문구 (모르는 유형은 pydantic 원문).
    """
    kind = err["type"]
    ctx = err.get("ctx") or {}
    if kind in _ERROR_TEXT:
        return _ERROR_TEXT[kind]
    if kind == "string_too_long":
        return f"너무 깁니다 (최대 {ctx['max_length']}자)"
    if kind == "string_too_short":
        return "비어 있을 수 없습니다" if ctx["min_length"] == 1 else f"너무 짧습니다 (최소 {ctx['min_length']}자)"
    if kind == "too_long":
        return f"개수가 너무 많습니다 (최대 {ctx['max_length']}개, 지금 {ctx['actual_length']}개)"
    if kind == "literal_error":
        return f"허용되지 않는 값입니다 (허용: {ctx['expected']})"
    return str(err["msg"]).removeprefix("Value error, ")


def _format_errors(exc: ValidationError) -> str:
    """검증 오류 전체를 한 문장으로 - 앞 3건만 위치·이유와 함께, 나머지는 개수로.

    Args:
        exc: pydantic 검증 오류.

    Returns:
        예: `스탠스 검증 실패 (2건): events[0].factors: 요인이 1개 이상 필요합니다; version: 허용되지 않는 값입니다 (허용: 1)`.
    """
    errors = exc.errors()
    parts = []
    for err in errors[:3]:
        where = _loc_text(err["loc"])
        parts.append(f"{where}: {_error_text(err)}" if where else _error_text(err))
    more = f" (외 {len(errors) - 3}건)" if len(errors) > 3 else ""
    return f"스탠스 검증 실패 ({len(errors)}건): " + "; ".join(parts) + more


def parse_stance(raw: Mapping[str, Any], now: datetime) -> Stance:
    """스탠스 초안(JSON 을 읽은 dict)을 검증해 모델로 바꾼다 (설계 §2-3 규칙 전부).

    Args:
        raw: 스탠스 dict (`json.loads` 결과).
        now: 지금 시각 (시간대 필수) - created_at 이 지금 + 5분보다 앞서면 미래로 보고 거부한다.

    Returns:
        검증된 `Stance` (시각 필드는 모두 서울 시각).

    Raises:
        StanceError: 형식·규칙 위반 (어느 항목이 왜 틀렸는지 한국어 문구, 첫 3건).
        ValueError: now 에 시간대가 없을 때 (코드 실수 - 스탠스 오류가 아니다).
    """
    now_seoul = _require_aware(now, "now").astimezone(SEOUL)
    try:
        stance = Stance.model_validate(dict(raw) if isinstance(raw, Mapping) else raw)
    except ValidationError as exc:
        raise StanceError(_format_errors(exc)) from exc
    if stance.created_at > now_seoul + FUTURE_SLACK:
        raise StanceError(
            f"created_at({stance.created_at:%Y-%m-%d %H:%M:%S}) 이 미래입니다 "
            f"(지금 {now_seoul:%Y-%m-%d %H:%M:%S} 보다 5분 넘게 앞섬)")
    return stance


# ---- 세기 계산 (설계 §3) -----------------------------------------------------------------------

# 요인 세기의 한도 - 사건이 몇 개든 요인 하나가 ±2.5 를 넘지 않는다
FACTOR_CLIP = 2.5
# 작성(created_at) 후 평일이 이만큼 넘게 지나면 파일 전체를 중립으로 본다
STALE_WEEKDAYS = 5
# 감쇠가 0 이 되기까지의 평일 수 (days 는 5일, weeks 는 20일에 걸쳐 직선으로 줄어든다)
_DAYS_SPAN = 5
_WEEKS_SPAN = 20


def weekdays_after(a: date, b: date) -> int:
    """a 다음 날부터 b 까지(b 포함)의 평일 수 - a < d ≤ b 인 평일 d 의 개수.

    휴장일은 모른다(주말만 뺀다). 주 단위로 묶어 세므로 간격이 길어도 빠르다.

    Args:
        a: 기준일 (이 날은 세지 않는다).
        b: 끝 날짜 (이 날은 센다).

    Returns:
        평일 수. b 가 a 와 같거나 앞서면 0.
    """
    days = (b - a).days
    if days <= 0:
        return 0
    weeks, rest = divmod(days, 7)
    count = weeks * 5  # 연속 7일에는 요일에 상관없이 평일이 5일
    first = a.weekday()
    for i in range(1, rest + 1):  # 남은 날(a + 7*weeks 다음 날부터)의 요일을 하나씩 본다
        if (first + i) % 7 < 5:
            count += 1
    return count


def decay(persistence: str, age: int) -> float:
    """지속성에 따른 감쇠 계수 - 재평가 없이 평일이 `age` 일 지난 사건이 얼마나 남았나 (설계 §3-2).

    Args:
        persistence: 지속성 등급 (day·days·weeks·long).
        age: 나이 - 마지막 평가 뒤 지난 평일 수 (0 이상).

    Returns:
        0~1. day 는 나이 0 일 때만 1, days 는 5일, weeks 는 20일에 걸쳐 직선으로 0 이 되고, long 은 늘 1.

    Raises:
        ValueError: 모르는 지속성 등급.
    """
    if persistence == "day":
        return 1.0 if age == 0 else 0.0
    if persistence == "days":
        return max(0.0, 1 - age / _DAYS_SPAN)
    if persistence == "weeks":
        return max(0.0, 1 - age / _WEEKS_SPAN)
    if persistence == "long":
        return 1.0
    raise ValueError(f"모르는 지속성 등급: {persistence!r} (허용: {', '.join(PERSIST_W)})")


def _event_age(last_assessed: date, today: date) -> int:
    """사건의 나이 - 마지막 평가 다음 평일부터 오늘까지의 평일 수.

    주말에 평가한 날짜는 다음 월요일로 본다(주말 평가는 월요일 세션용이라 월요일에 나이 0).
    오늘보다 뒤의 평가일(저녁에 다음 거래일용으로 평가)은 나이 0.

    Args:
        last_assessed: 사건의 마지막 평가일(평가 대상 거래일).
        today: 오늘.

    Returns:
        나이 (0 이상).
    """
    base = last_assessed
    while base.weekday() >= 5:  # 토·일 → 월
        base += timedelta(days=1)
    return weekdays_after(base, today)


def event_strength(ev: Event, today: date) -> float:
    """사건 1건의 세기 = 심각성 × 전개 × 이미반영 × 감쇠(나이) (설계 §3-1). 종료(resolved) 사건은 0.

    Args:
        ev: 검증된 사건.
        today: 오늘 (나이를 셀 기준일).

    Returns:
        세기 (0 이상, 반올림하지 않은 값).
    """
    if ev.status == "resolved":
        return 0.0
    return (SEVERITY_W[ev.severity.grade] * OUTLOOK_W[ev.outlook.grade] * PRICED_W[ev.priced_in.grade]
            * decay(ev.persistence.grade, _event_age(ev.last_assessed, today)))


def is_stale(stance: Stance, today: date) -> bool:
    """오래된 파일인가 - 작성일(서울) 이후 평일이 5일을 넘게 지났으면 True (설계 §3-2).

    예약 작업이 고장 나도 옛 판단이 계속 남지 않게, 호출부는 True 면 스탠스를 없는 것(중립)으로 본다.

    Args:
        stance: 검증된 스탠스.
        today: 오늘.

    Returns:
        평일 수 > `STALE_WEEKDAYS` 이면 True.
    """
    return weekdays_after(stance.created_at.date(), today) > STALE_WEEKDAYS


def factor_intensities(stance: Stance, today: date) -> Dict[str, float]:
    """요인별 세기 G = Σ 사건(방향 × 세기 × 지속성 가중)을 ±2.5 로 자른 값 (설계 §3-3).

    지속성 가중(day 0.3·days 0.7·weeks 1.0·long 1.2)은 하루짜리 충격으로 오버나잇 포트폴리오(자산배분)를 흔들지 않으려는
    것이다. 가중 없는 초단타용 F 는 2026-10-29 에 없앴다(뉴스 스탠스는 자산배분 전용).

    Args:
        stance: 검증된 스탠스.
        today: 오늘.

    Returns:
        `FACTORS` 6개 키 모두, 소수 4자리. 영향 없는 요인은 0.0.
    """
    totals = {f: 0.0 for f in FACTORS}
    for ev in stance.events:
        strength = event_strength(ev, today) * PERSIST_W[ev.persistence.grade]
        for factor, direction in ev.factors.items():
            totals[factor] += direction * strength
    # 마지막 `+ 0.0` 은 부동소수점 찌꺼기(-2e-16)가 -0.0 으로 반올림돼 "-0.0" 으로 보이는 것을 막는다
    return {f: round(max(-FACTOR_CLIP, min(FACTOR_CLIP, v)), 4) + 0.0 for f, v in totals.items()}


def format_intensities(f: Mapping[str, float]) -> str:
    """요인 세기를 한 줄로 - 0 이 아닌 것만 `FACTORS` 순서로 "지정학 +1.9, 유가 -1.2" 꼴 (알림·화면용).

    소수 1자리로 반올림해 0.0 이 되는 값은 "+0.0" 으로 보이지 않게 뺀다.

    Args:
        f: 요인 → 세기 (없는 요인은 0 으로 본다).

    Returns:
        쉼표로 이은 문장. 보일 것이 없으면 "없음".
    """
    parts = [f"{FACTOR_LABELS[k]} {f[k]:+.1f}" for k in FACTORS if round(f.get(k, 0.0), 1) != 0]
    return ", ".join(parts) if parts else "없음"


# ---- 위성 종목·변환표 (설계 §4) -----------------------------------------------------------------

# 뉴스용 위성 종목 - 요인 영역마다 ETF 1개. KIS 종목 마스터(kospi_code.mst, 2026-10-22)로 ETF(그룹 EF)임과 이름에
# 인버스·레버리지·2X·합성이 없음을 확인하고, 모의 서버 시세로 거래대금·스프레드를 본 뒤 고른 것이다.
# 선택 근거 표: docs/research-log.md §6
SATELLITES: Dict[str, str] = {"defense": "449450", "oil": "261220", "bond": "305080", "usd": "261240"}
SATELLITE_NAMES: Dict[str, str] = {
    "449450": "PLUS K방산", "261220": "KODEX WTI원유선물(H)", "305080": "TIGER 미국채10년선물", "261240": "KODEX 미국달러선물",
}

# 요인 세기 1당 기존 종목 비중 변화(%p) - 표에 없는 종목·요인은 0. 잠정값이라 쌓인 기록으로 보정한다 (테스트로 고정).
# 기존 4종목 코드는 `AllocParams.assets` 기본값과 같다: 069500 KODEX 200, 143850 S&P500(H), 133690 나스닥100, 132030 골드(H)
TILT_TABLE: Dict[str, Dict[str, float]] = {
    "geopolitics": {"069500": -2.0, "143850": -1.0, "133690": -1.0, "132030": 2.5},
    "oil": {"069500": -1.0},
    "us_market": {"069500": 1.0, "143850": 2.0, "133690": 2.0},
    "rates": {"143850": -1.0, "133690": -2.0, "132030": -1.0},
    "krw": {"069500": -2.0},
    "korea": {"069500": 2.5},
}

# 요인 → (위성 키, 계수, 부호): 위성 비중(%) = 계수 × max(부호 × G[요인], 0). 부호 -1 은 그 요인이 음수(금리 하락)일 때 산다.
SAT_TABLE: Dict[str, Tuple[str, float, int]] = {
    "geopolitics": ("defense", 2.0, 1),
    "oil": ("oil", 2.5, 1),
    "rates": ("bond", 2.5, -1),
    "krw": ("usd", 2.0, 1),
}

# `check_adjusted` 의 비교 여유 - 결과를 소수 6자리로 반올림하므로(종목마다 최대 5e-7) 한도 경계·합계 1 에서 생기는 오차
_CHECK_TOL = 1e-5


def _finite(value: float) -> float:
    """NaN·±inf 는 0 으로 바꾼다 - 요인 세기가 깨져 들어와도 비중·방향이 NaN 이 되지 않게.

    Args:
        value: 요인 세기.

    Returns:
        유한하면 value 그대로, 아니면 0.0.
    """
    return value if math.isfinite(value) else 0.0


@dataclass(frozen=True)
class NewsLimits:
    """자산배분에 뉴스를 반영하는 한도 (계좌별 설정, 설계 §5-2).

    Attributes:
        tilt_max_pct: 기존 종목이 기본 비중에서 움직일 수 있는 폭 (±%p).
        sat_each_pct: 위성 종목 하나의 상한 (%).
        sat_max_pct: 위성 종목 합계의 상한 (%).
    """

    tilt_max_pct: float = 10.0
    sat_each_pct: float = 5.0
    sat_max_pct: float = 10.0


def adjust_weights(
    base: Mapping[str, float], g: Mapping[str, float], limits: NewsLimits,
) -> Tuple[Dict[str, float], Dict[str, float]]:
    """기본 비중을 뉴스 스탠스로 조정한다 (설계 §5-3 의 1~4 를 그 순서대로).

    1. 기존 종목 기울기 t = Σ 표[요인][종목] × G[요인] (%p) 를 ±T 로, 또 비중이 0 아래로 가지 않게 자른다.
    2. 위성 s = Σ 계수 × max(부호 × G, 0) (%) 를 [0, E] 로 자르고, 합이 M 을 넘으면 비율대로 줄여 합 = M.
    3. 돈 마련: 쓸 수 있는 몫 = 현금(1 - Σ기본) + 줄이는 종목의 줄인 몫. 늘리는 쪽(양의 기울기·위성)의 합이 이를 넘으면
       늘리는 쪽만 같은 비율 k 로 줄인다 - 스탠스와 무관한 종목·줄이는 쪽은 건드리지 않고 레버리지도 없다.
    4. 결과 = 기본 + 기울기, 위성은 비중 그대로.

    NaN·±inf 요인 값은 0 으로 본다. 기울기가 정확히 0 인 종목은 기본 비중을 반올림 없이 그대로 돌려준다(호출부가
    `core[code] == base[code]` 로 바뀐 종목을 가릴 수 있게). `base` 에 이미 들어 있는 위성 종목은 위성에서 빼서(이중 계산·
    돈 마련 부담 방지) 결과 `sats` 에 나오지 않고, 그 종목은 기존 종목처럼 기울기 0 으로 `core` 에 남는다.

    Args:
        base: 기본 비중 (종목 코드 → 0~1, 위험자산만). 표에 없는 종목은 기울기 0.
        g: 자산배분 요인 세기 G (`factor_intensities`). 없는 요인은 0.
        limits: 기울기·위성 한도.

    Returns:
        (기존 종목 조정 비중, 위성 코드 → 비중). 조정된 종목과 위성은 소수 6자리 비중(0~1)이고, 위성은 0 이어도
        `base` 에 없는 종목은 모두 들어 있다. 현금 ETF 비중(1 - 합계)은 호출부가 계산한다.
    """
    tilt_cap = limits.tilt_max_pct
    clean = {factor: _finite(g.get(factor, 0.0)) for factor in FACTORS}
    # 1. 기존 종목 기울기 (%p)
    tilt: Dict[str, float] = {}
    for code, weight in base.items():
        raw = sum(row.get(code, 0.0) * clean[factor] for factor, row in TILT_TABLE.items())
        tilt[code] = max(max(-tilt_cap, min(tilt_cap, raw)), -100.0 * weight)
    # 2. 위성 비중 (%) - base 에 이미 있는 위성 종목은 뺀다
    sat = {key: 0.0 for key, code in SATELLITES.items() if code not in base}
    for factor, (key, coef, sign) in SAT_TABLE.items():
        if key in sat:
            sat[key] += coef * max(sign * clean[factor], 0.0)
    sat = {key: min(value, limits.sat_each_pct) for key, value in sat.items()}
    sat_total = sum(sat.values())
    if sat_total > limits.sat_max_pct:
        sat = {key: value * limits.sat_max_pct / sat_total for key, value in sat.items()}
    # 3. 돈 마련 - 늘리는 쪽만 줄인다 (기본 합이 1 을 넘는 이상한 입력이어도 현금은 음수로 치지 않는다)
    available = max(0.0, 100.0 * (1.0 - sum(base.values()))) + sum(max(-t, 0.0) for t in tilt.values())
    needed = sum(max(t, 0.0) for t in tilt.values()) + sum(sat.values())
    if needed > available:
        k = available / needed
        tilt = {code: t * k if t > 0 else t for code, t in tilt.items()}
        sat = {key: value * k for key, value in sat.items()}
    # 4. 결과 (마지막 `+ 0.0` 은 -0.0 을 0.0 으로). 기울기 0 이면 기본 비중 그대로
    core = {code: base[code] if t == 0 else round(base[code] + t / 100.0, 6) + 0.0 for code, t in tilt.items()}
    sats = {SATELLITES[key]: round(value / 100.0, 6) + 0.0 for key, value in sat.items()}
    return core, sats


def check_adjusted(
    core: Mapping[str, float], sats: Mapping[str, float], n_assets: int, limits: NewsLimits,
    core_share: Optional[float] = None,
) -> None:
    """조정 결과가 안전 범위인지 검사한다 (설계 §5-3 의 5) - 호출부는 실패하면 그날 기본 비중으로 재조정한다.

    유한한 수·음수 없음·전체 합 ≤ 1·기존 종목 ≤ 1/N + T·위성 ≤ E·위성 합 ≤ M. 반올림 오차를 위해 `_CHECK_TOL` 만큼 여유를 둔다.

    Args:
        core: 기존 종목 조정 비중 (`adjust_weights` 의 첫 결과).
        sats: 위성 비중 (`adjust_weights` 의 둘째 결과).
        n_assets: 기존 위험자산 수 N (기본 비중의 균등 몫 1/N 계산용).
        limits: 한도.
        core_share: 기존 종목 한 개의 기본 최대 비중. 주면 상한 = core_share + T (rotation 처럼 기본이 1/N 보다 큰 전략),
            None 이면 1/N + T.

    Raises:
        ValueError: 위 규칙을 어길 때 (어느 항목이 왜인지 한국어 문구), 또는 n_assets 가 1 보다 작을 때.
    """
    if n_assets < 1:
        raise ValueError(f"n_assets 는 1 이상이어야 합니다: {n_assets}")
    share = 1.0 / n_assets if core_share is None else core_share
    core_cap = share + limits.tilt_max_pct / 100.0
    core_text = (
        f"1/{n_assets} + {limits.tilt_max_pct:g}%p" if core_share is None
        else f"기본 최대 {core_share:.4f} + {limits.tilt_max_pct:g}%p"
    )
    sat_cap = limits.sat_each_pct / 100.0
    for label, weights, cap, cap_text in (
        ("기존 종목", core, core_cap, core_text),
        ("위성", sats, sat_cap, f"종목당 {limits.sat_each_pct:g}%"),
    ):
        for code, weight in weights.items():
            if not math.isfinite(weight):
                raise ValueError(f"{label} {code} 비중이 유한한 수가 아닙니다: {weight}")
            if weight < 0:
                raise ValueError(f"{label} {code} 비중이 음수입니다: {weight:.4f}")
            if weight > cap + _CHECK_TOL:
                raise ValueError(f"{label} {code} 비중 {weight:.4f} 이 상한 {cap:.4f} ({cap_text}) 을 넘습니다")
    sat_total = sum(sats.values())
    if sat_total > limits.sat_max_pct / 100.0 + _CHECK_TOL:
        raise ValueError(f"위성 합계 {sat_total:.4f} 이 상한 {limits.sat_max_pct / 100.0:.4f} 을 넘습니다")
    total = sum(core.values()) + sat_total
    if total > 1.0 + _CHECK_TOL:
        raise ValueError(f"전체 비중 합계 {total:.4f} 이 1 을 넘습니다")


def stance_weights(
    base: Mapping[str, float], g: Mapping[str, float], limits: NewsLimits, fully_invested: bool = False,
) -> Tuple[Dict[str, float], Dict[str, float], str]:
    """조정 → 검사 → 실패면 기본 비중 (설계 §5-3 의 1~5) - 자산배분 실행기·계획 미리보기·`scripts/news_stance.py` 공용.

    `adjust_weights` 로 조정하고 `check_adjusted` 로 검사한다. 어느 단계에서 어떤 예외가 나든 올리지 않고 기본 비중으로
    돌아간다 - 스탠스 때문에 재조정 전체를 거르지 않는다(실패하면 중립).

    rotation 규칙(`fully_invested`): 스탠스가 현금을 만들지 않게 기본 비중의 합을 지킨다 - 줄이기만 한 몫(스탠스가 만든 현금
    = Σ기본 − Σ조정 − Σ위성)만 기본 비중이 0 보다 큰 종목에 기본 비중 비율대로 되돌린다(소수 6자리 반올림). 돈 마련으로
    이미 쓰인 몫은 남지 않으므로 그대로다. 기본 합이 1 보다 작으면(장중에 고른 종목을 `alloc_assets` 에서 뺀 날) 그 모자란
    몫은 스탠스가 만든 현금이 아니라 되돌리지 않는다 - 남은 종목을 상한 너머로 키워 검사 실패·오류 알림을 내지 않게.
    기존 종목 상한은 `max(1/N, 기본 최대 비중) + T` 이다 - 기본이 모두 1/N 이하인 ma120·composite 는 지금과 같다.

    Args:
        base: 기본 비중 (위험자산 코드 → 0~1, 현금 ETF 는 넣지 않는다). 종목 수가 1/N 검사의 N 이다.
        g: 자산배분 요인 세기 G.
        limits: 기울기·위성 한도.
        fully_invested: True 면 남는 몫을 고른 종목에 되돌려 현금을 만들지 않는다 (rotation).

    Returns:
        (기존 종목 비중, 위성 비중, 오류). 성공이면 `adjust_weights` 결과와 빈 문자열, 실패면 (base 복사본, {}, 사유 -
        예외 문구, 비었으면 예외 이름).
    """
    try:
        core, sats = adjust_weights(base, g, limits)
        if fully_invested:
            leftover = sum(base.values()) - sum(core.values()) - sum(sats.values())  # 스탠스가 만든 현금
            held_total = sum(w for w in base.values() if w > 0)
            if leftover > _CHECK_TOL and held_total > 0:
                core = {
                    code: round(w + leftover * base[code] / held_total, 6) if base[code] > 0 else w
                    for code, w in core.items()
                }
        share = max(1.0 / len(base), max(base.values())) if base else None
        check_adjusted(core, sats, len(base), limits, core_share=share)
    except Exception as e:  # 검사 위반(ValueError)뿐 아니라 계산 중 무엇이 나도 기본 비중으로
        return dict(base), {}, str(e) or type(e).__name__
    return core, sats, ""


# 비중 변화 설명에서 이보다 작은 변화(%p)는 "+0.0" 으로 보이므로 뺀다
_SHOW_MIN_PCT = 0.05
# 보일 변화가 없을 때 `describe_tilt` 의 문구 (자산배분 실행기가 '조정 없음' 이벤트를 가리는 데도 쓴다)
NO_TILT = "조정 없음"


def describe_tilt(
    base: Mapping[str, float], core: Mapping[str, float], sats: Mapping[str, float], names: Mapping[str, str],
) -> str:
    """조정 내용을 한 줄로 - 예: "골드 +4.9%p, KODEX 200 -3.9%p, PLUS K방산 3.9%" (이벤트·알림·보고서용).

    기존 종목의 변화(절댓값 큰 순, 0.05%p 미만은 뺌)를 먼저, 비중이 0 보다 큰 위성(큰 순, 0.05% 미만은 뺌)을 뒤에 쓴다.

    Args:
        base: 기본 비중.
        core: 조정된 기존 종목 비중 (`adjust_weights` 첫 결과). base 에 없는 종목은 기본 0 으로 본다.
        sats: 위성 비중.
        names: 종목 코드 → 이름. 없으면 위성 이름표(`SATELLITE_NAMES`), 그것도 없으면 코드를 쓴다.

    Returns:
        쉼표로 이은 문장. 보일 것이 없으면 "조정 없음".
    """
    def name_of(code: str) -> str:
        """종목 이름 (names → 위성 이름표 → 코드)."""
        return names.get(code) or SATELLITE_NAMES.get(code) or code

    changes = [(code, (weight - base.get(code, 0.0)) * 100.0) for code, weight in core.items()]
    changes = [(code, delta) for code, delta in changes if abs(delta) >= _SHOW_MIN_PCT]
    changes.sort(key=lambda item: -abs(item[1]))  # 정렬은 안정적이라 같은 크기는 입력 순서를 지킨다
    parts = [f"{name_of(code)} {delta:+.1f}%p" for code, delta in changes]
    held = sorted(((code, weight * 100.0) for code, weight in sats.items() if weight * 100.0 >= _SHOW_MIN_PCT),
                  key=lambda item: -item[1])
    parts += [f"{name_of(code)} {pct:.1f}%" for code, pct in held]
    return ", ".join(parts) if parts else NO_TILT
