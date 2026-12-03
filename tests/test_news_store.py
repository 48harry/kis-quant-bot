"""뉴스 스탠스 파일 계층 (runtime/news_stance.py) 테스트 - 읽기 상태·mtime 캐시·이벤트·끄기 상태·원자 저장.

모든 파일은 tmp_path 아래이고 시계는 가짜다 (실제 config/·logs/ 와 실제 시각에 기대지 않는다).
"""

import dataclasses
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from strategy_builder.runtime import BOT_STATE, news_stance
from strategy_builder.runtime.news_stance import (
    NEWS, NewsStanceStore, StanceView, news_log_dir, override_path, stance_path, write_stance,
)
from strategy_builder.runtime.profile import PROJECT_ROOT
from strategy_builder.strategies.news import SEOUL, Stance, StanceError, parse_stance
from tests.news_samples import sample_event, sample_stance

FRI_MORNING = datetime(2026, 10, 23, 9, 30)  # 시간대 없음 = 서울 현지 시각. 샘플 스탠스(09:14:05 작성)보다 뒤


class Clock:
    """바꿀 수 있는 가짜 시계."""

    def __init__(self, t: datetime = FRI_MORNING) -> None:
        """시작 시각을 정한다."""
        self.t = t

    def __call__(self) -> datetime:
        """지금 시각."""
        return self.t


def _store(tmp_path: Path, clock: Clock = None) -> NewsStanceStore:
    """tmp_path 안의 파일을 읽는 저장소 (시계는 clock, 기본 금요일 아침)."""
    return NewsStanceStore(tmp_path / "stance.json", tmp_path / "override.json", now=clock or Clock())


def _write(tmp_path: Path, raw: Dict[str, Any] = None, clock: Clock = None) -> Stance:
    """tmp_path/stance.json 에 스탠스를 저장한다 (이력은 tmp_path/hist)."""
    return write_stance(raw or sample_stance(), now=(clock.t if clock else FRI_MORNING),
                        path=tmp_path / "stance.json", log_dir=tmp_path / "hist")


def _bump_mtime(path: Path) -> None:
    """파일 수정 시각을 확실히 앞으로 민다 (같은 크기로 빨리 다시 쓴 파일을 캐시가 새 버전으로 알아보게)."""
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))


def _events() -> List[str]:
    """BOT_STATE 이벤트 문구 (오래된 것부터)."""
    return [e["message"] for e in reversed(BOT_STATE.snapshot()["events"])]


@pytest.fixture(autouse=True)
def _clean_events():
    """테스트마다 이벤트 목록을 비운다."""
    BOT_STATE.reset()
    yield
    BOT_STATE.reset()


# ---- 경로 ------------------------------------------------------------------------------------


def test_paths_follow_env_and_resolve_relative_to_project(tmp_path, monkeypatch):
    monkeypatch.setenv("NEWS_STANCE_PATH", str(tmp_path / "a.json"))
    monkeypatch.setenv("NEWS_OVERRIDE_PATH", "rel/o.json")
    monkeypatch.setenv("NEWS_LOG_DIR", str(tmp_path / "hist"))
    assert stance_path() == tmp_path / "a.json"
    assert override_path() == PROJECT_ROOT / "rel" / "o.json"  # 상대 경로는 프로젝트 기준
    assert news_log_dir() == tmp_path / "hist"


def test_default_paths(monkeypatch):
    for name in ("NEWS_STANCE_PATH", "NEWS_OVERRIDE_PATH", "NEWS_LOG_DIR"):
        monkeypatch.delenv(name)
    assert stance_path() == PROJECT_ROOT / "config" / "news_stance.json"
    assert news_log_dir() == PROJECT_ROOT / "logs" / "news"
    monkeypatch.setenv("KIS_ENV", "demo")
    assert override_path() == PROJECT_ROOT / "config" / "news_override.demo.json"
    monkeypatch.setenv("KIS_ENV", "real")
    assert override_path() == PROJECT_ROOT / "config" / "news_override.real.json"


def test_conftest_isolates_news_paths():
    """테스트는 실제 config/·logs/ 에 쓰지 않는다 (conftest 가 임시 경로로 돌림)."""
    for p in (stance_path(), override_path(), news_log_dir()):
        assert not p.is_relative_to(PROJECT_ROOT)


# ---- 읽기 상태 ---------------------------------------------------------------------------------


def test_view_states(tmp_path):
    store = _store(tmp_path)
    assert store.view(True) == StanceView("none")  # 파일 없음
    assert not store.view(True).active

    stance = _write(tmp_path)
    v = store.view(True)
    assert v.status == "active" and v.active and v.reason == ""
    assert v.stance == stance
    # high 1.5 × escalating 1.3 × not_yet 1.0 × (같은 날 감쇠 1) - 지정학·유가 방향 +1
    assert v.alloc["geopolitics"] == pytest.approx(1.95) and v.alloc["oil"] == pytest.approx(1.95)  # weeks 가중 1.0
    assert v.alloc["krw"] == 0.0

    # 꺼져 있어도 정상 파일이면 내용은 싣는다 (화면용) - 상태가 active 가 아니라 적용은 안 된다
    off = store.view(False)
    assert off == StanceView("disabled", stance=stance, alloc=v.alloc)
    assert not off.active

    store.set_override(True)
    today_off = store.view(True)
    assert today_off == StanceView("disabled_today", stance=stance, alloc=v.alloc)
    assert not today_off.active
    assert store.view(False).status == "disabled"  # 설정 꺼짐이 먼저
    store.set_override(False)
    assert store.view(True).status == "active"


def test_disabled_views_carry_stance_when_file_is_fine(tmp_path):
    store = _store(tmp_path)
    stance = _write(tmp_path)
    on = store.view(True)
    store.set_override(True)
    for enabled in (True, False):  # 오늘 끔 / 설정 꺼짐
        v = store.view(enabled)
        assert v.status == ("disabled_today" if enabled else "disabled")
        assert not v.active and v.reason == ""
        assert v.stance == stance and v.alloc == on.alloc
        assert v.alloc["oil"] == pytest.approx(1.95)


@pytest.mark.parametrize("enabled, status", [(True, "disabled_today"), (False, "disabled")])
def test_disabled_with_bad_file_keeps_status_and_reports_problem(tmp_path, enabled, status):
    clock = Clock()
    store = _store(tmp_path, clock)
    store.set_override(True)
    path = tmp_path / "stance.json"
    # 파일 없음
    v = store.view(enabled)
    assert (v.status, v.stance, v.alloc, v.reason) == (status, None, {}, "스탠스 파일 없음")
    # 형식 오류 (JSON)
    path.write_text("{", encoding="utf-8")
    v = store.view(enabled)
    assert (v.status, v.stance, v.alloc) == (status, None, {})
    assert v.reason.startswith("형식 오류: ") and "JSON" in v.reason and not v.active
    # 검증 오류
    path.write_text(json.dumps(sample_stance(version=2)), encoding="utf-8")
    v = store.view(enabled)
    assert v.stance is None and v.reason.startswith("형식 오류: 스탠스 검증 실패")
    # 오래됨 (평일 6일 뒤)
    _write(tmp_path)
    clock.t = datetime(2026, 11, 2, 9, 30)
    store.set_override(True)  # 날이 바뀌면 끄기가 풀리니 그날 다시 끈다
    v = store.view(enabled)
    assert (v.status, v.stance, v.alloc) == (status, None, {})
    assert v.reason.startswith("오래됨: ") and "5일 넘게" in v.reason


def test_disabled_views_share_the_parse_cache(tmp_path, monkeypatch):
    calls: List[int] = []
    real = news_stance.parse_stance

    def counting(raw: Any, now: datetime) -> Stance:
        calls.append(1)
        return real(raw, now)

    monkeypatch.setattr(news_stance, "parse_stance", counting)
    store = _store(tmp_path)
    _write(tmp_path)
    calls.clear()
    store.view(True)
    store.view(False)
    store.set_override(True)
    store.view(True)
    assert len(calls) == 1  # 켜짐·꺼짐·오늘 끔 모두 같은 캐시


def test_poll_event_shows_written_time_of_earlier_day_stance(tmp_path):
    """세션 시작 때 지난 거래일 스탠스를 읽으면 그 작성 날짜가 보인다 - 12/1 09:48 에 11/30 스탠스가 '갱신'으로만 떠서
    오늘 것처럼 디스코드에 알려졌다 (research-log §2-42)."""
    _write(tmp_path)  # 금요일 10/23 09:14 작성
    store = _store(tmp_path, Clock(datetime(2026, 10, 26, 9, 48)))  # 다음 월요일 세션 시작
    got = _notified()
    assert store.poll(True).status == "active"
    assert got == [("뉴스 스탠스 갱신 (예약, 10/23 09:14 작성, 사건 1건): 지정학 +1.9, 유가 +1.9", True)]


def test_view_carries_alloc_intensities_only(tmp_path):
    """보기의 요인 세기는 자산배분 G (지속성 가중) 하나 - 뉴스 스탠스는 자산배분 전용이다 (2026-10-29, 초단타는 시장 스탠스)."""
    _write(tmp_path, sample_stance(events=[sample_event(persistence={"grade": "day", "why": "하루짜리"})]))
    v = _store(tmp_path).view(True)
    assert v.alloc["oil"] == pytest.approx(1.95 * 0.3)  # 하루짜리 충격은 줄인다
    assert [f.name for f in dataclasses.fields(StanceView)] == ["status", "reason", "stance", "alloc"]
    store = _store(tmp_path)
    store.poll(True)
    assert _events() == ["뉴스 스탠스 갱신 (예약, 10/23 09:14 작성, 사건 1건): 지정학 +0.6, 유가 +0.6"]  # 알림도 G


def test_invalid_file_is_neutral_with_reason(tmp_path):
    (tmp_path / "stance.json").write_text("{", encoding="utf-8")
    v = _store(tmp_path).view(True)
    assert v.status == "invalid" and not v.active
    assert "JSON" in v.reason
    assert v.stance is None and v.alloc == {}


@pytest.mark.parametrize("content, expect", [
    (b"[]", "스탠스 검증 실패"),  # JSON 은 맞지만 객체가 아님
    (b'{"version": 1}', "스탠스 검증 실패"),
    (b"\xff\xfe\x00bad", "UnicodeDecodeError"),
    (json.dumps(sample_stance(created_at="2026-10-23T09:40:00+09:00")).encode(), "미래"),
    # 연도가 터무니없으면 pydantic 이 아니라 OverflowError 가 새어 나온다 - 그래도 봇은 중립으로 간다
    (json.dumps(sample_stance(created_at="9999-12-31T23:59:59-12:00")).encode(), "OverflowError"),
], ids=["not-object", "missing", "bad-utf8", "future", "absurd-year"])
def test_any_bad_content_is_invalid_not_a_crash(tmp_path, content, expect):
    (tmp_path / "stance.json").write_bytes(content)
    v = _store(tmp_path).view(True)
    assert v.status == "invalid" and expect in v.reason


def test_unreadable_path_is_invalid(tmp_path):
    (tmp_path / "stance.json").mkdir()  # 파일 자리에 폴더 - stat 은 되지만 읽지 못한다
    v = _store(tmp_path).view(True)
    assert v.status == "invalid" and "읽지 못했습니다" in v.reason


def test_bom_file_is_accepted(tmp_path):
    """PowerShell 이 BOM 을 붙여 저장한 파일도 읽는다."""
    (tmp_path / "stance.json").write_bytes(b"\xef\xbb\xbf" + json.dumps(sample_stance()).encode("utf-8"))
    assert _store(tmp_path).view(True).status == "active"


def test_strength_computation_error_is_invalid(tmp_path, monkeypatch):
    """세기 계산에서 난 오류도 중립 (읽기·해석뿐 아니라 view 전체가 안전)."""
    _write(tmp_path)

    def boom(*a: Any, **k: Any) -> None:
        raise OverflowError("boom")

    monkeypatch.setattr(news_stance, "factor_intensities", boom)
    v = _store(tmp_path).view(True)
    assert v.status == "invalid" and "boom" in v.reason


def test_stale_file(tmp_path):
    clock = Clock(datetime(2026, 10, 30, 9, 30))  # 작성(금) 뒤 평일 5일 = 아직 적용
    store = _store(tmp_path, clock)
    _write(tmp_path)
    assert store.view(True).status == "active"
    clock.t = datetime(2026, 11, 2, 9, 30)  # 평일 6일 뒤
    v = store.view(True)
    assert v.status == "stale" and not v.active
    assert "5일 넘게" in v.reason and "2026-10-23" in v.reason
    assert v.stance is not None and v.alloc == {}


def test_intensities_use_today_each_time_without_reparse(tmp_path):
    clock = Clock()
    store = _store(tmp_path, clock)
    _write(tmp_path)
    assert store.view(True).alloc["oil"] == pytest.approx(1.95)
    clock.t = datetime(2026, 10, 26, 9, 30)  # 다음 월요일: 평일 1일 지남 → weeks 감쇠 1 - 1/20
    assert store.view(True).alloc["oil"] == pytest.approx(1.95 * 0.95)


def test_aware_clock_is_converted_to_seoul_date(tmp_path):
    """UTC 로 금요일 22:00 이면 서울은 토요일 07:00 - 오늘은 서울 날짜."""
    clock = Clock(datetime(2026, 10, 23, 22, 0, tzinfo=timezone.utc))
    store = _store(tmp_path, clock)
    _write(tmp_path, clock=Clock())
    store.set_override(True)
    assert json.loads((tmp_path / "override.json").read_text("utf-8"))["day"] == "2026-10-24"
    assert store.override_today()


def test_cache_reparses_only_on_change(tmp_path, monkeypatch):
    calls: List[int] = []
    real = news_stance.parse_stance

    def counting(raw: Any, now: datetime) -> Stance:
        calls.append(1)
        return real(raw, now)

    monkeypatch.setattr(news_stance, "parse_stance", counting)
    store = _store(tmp_path)
    _write(tmp_path)
    calls.clear()  # 저장(write_stance)도 검증하느라 parse_stance 를 부른다 - 읽기 쪽만 센다
    v1 = store.view(True)
    v2 = store.view(True)
    assert len(calls) == 1 and v1.stance is v2.stance
    # 파일이 바뀌면 (같은 크기라도 mtime 이 바뀌면) 다시 해석
    path = tmp_path / "stance.json"
    path.write_bytes(path.read_bytes().replace(b"09:14:05", b"09:14:06"))
    _bump_mtime(path)
    assert store.view(True).stance.created_at.second == 6
    assert len(calls) == 2
    # 크기가 바뀌어도 다시 해석
    _write(tmp_path, sample_stance(summary="요약이 길어졌다 " * 3))
    calls.clear()
    assert store.view(True).stance.summary.startswith("요약이 길어졌다")
    assert len(calls) == 1


def test_failures_are_not_cached_and_deleted_file_is_none(tmp_path):
    store = _store(tmp_path)
    path = tmp_path / "stance.json"
    path.write_text("{", encoding="utf-8")
    assert store.view(True).status == "invalid"
    _write(tmp_path)  # 고치면 바로 읽힌다
    assert store.view(True).status == "active"
    path.write_text("{", encoding="utf-8")  # 다시 깨지면 옛 정상 값을 붙들지 않고 중립
    assert store.view(True).status == "invalid"
    path.unlink()
    assert store.view(True).status == "none"
    _write(tmp_path)  # 삭제 뒤 다시 저장해도 캐시가 남아 있지 않다
    assert store.view(True).status == "active"


def test_concurrent_views_parse_once(tmp_path, monkeypatch):
    calls: List[int] = []
    real = news_stance.parse_stance

    def counting(raw: Any, now: datetime) -> Stance:
        calls.append(1)
        time.sleep(0.02)  # 잠금이 없으면 다른 스레드가 이 사이에 끼어든다
        return real(raw, now)

    monkeypatch.setattr(news_stance, "parse_stance", counting)
    store = _store(tmp_path)
    _write(tmp_path)
    calls.clear()
    results: List[str] = []
    barrier = threading.Barrier(8)

    def worker() -> None:
        """동시에 view 를 부른다."""
        barrier.wait()
        results.append(store.view(True).status)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == ["active"] * 8 and len(calls) == 1


def test_global_store_resolves_paths_late(monkeypatch):
    """모듈 전역 NEWS 는 import 때가 아니라 호출 때 환경변수 경로를 쓴다."""
    monkeypatch.setattr(NEWS, "_now", Clock())
    assert NEWS.view(True).status == "none"
    write_stance(sample_stance(), now=FRI_MORNING)  # 기본 경로 (conftest 의 임시 경로)
    assert stance_path().exists() and NEWS.view(True).status == "active"


# ---- poll 이벤트 -------------------------------------------------------------------------------


def _notified() -> List[Tuple[str, bool]]:
    """BOT_STATE 알림기에 걸린 (문구, notify) 를 모으는 기록기를 단다."""
    got: List[Tuple[str, bool]] = []
    BOT_STATE.set_notifier(lambda event, notify: got.append((event["message"], notify)))
    return got


def test_poll_emits_once_per_change(tmp_path):
    store = _store(tmp_path)
    got = _notified()
    assert store.poll(True).status == "none"
    assert _events() == []  # 처음부터 파일이 없는 것은 알리지 않는다
    _write(tmp_path)
    for _ in range(3):  # 같은 상태를 계속 봐도 한 번
        assert store.poll(True).status == "active"
    assert _events() == ["뉴스 스탠스 갱신 (예약, 10/23 09:14 작성, 사건 1건): 지정학 +1.9, 유가 +1.9"]
    assert got == [("뉴스 스탠스 갱신 (예약, 10/23 09:14 작성, 사건 1건): 지정학 +1.9, 유가 +1.9", True)]  # active 는 외부 알림도
    # 새 버전(작성 시각이 다름)은 한 번 더, 직접 입력은 '직접'
    _write(tmp_path, sample_stance(created_at="2026-10-23T09:20:00+09:00", source="manual",
                                   events=[sample_event(), sample_event(id="other", factors={"krw": -1})]))
    store.poll(True)
    store.poll(True)
    assert len(_events()) == 2
    assert _events()[1].startswith("뉴스 스탠스 갱신 (직접, 10/23 09:20 작성, 사건 2건): ")
    # 날이 바뀌어 세기가 줄어도 같은 파일이면 이벤트 없음
    store._now.t = datetime(2026, 10, 26, 9, 30)
    store.poll(True)
    assert len(_events()) == 2


def test_poll_invalid_then_fixed(tmp_path, caplog):
    store = _store(tmp_path)
    got = _notified()
    (tmp_path / "stance.json").write_text("{", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger=news_stance.logger.name):
        store.poll(True)
        store.poll(True)
    assert len(_events()) == 1
    assert _events()[0].startswith("뉴스 스탠스 형식 오류 - 중립으로 동작: 스탠스 파일이 올바른 JSON 이 아닙니다")
    assert got[0][1] is False  # 오류 이벤트는 알림 요청(notify)이 아니다
    assert any("형식 오류" in r.message for r in caplog.records)
    _write(tmp_path)
    store.poll(True)
    assert len(_events()) == 2 and _events()[1].startswith("뉴스 스탠스 갱신")


def test_poll_stale_event_once(tmp_path):
    clock = Clock()
    store = _store(tmp_path, clock)
    _write(tmp_path)
    store.poll(True)
    clock.t = datetime(2026, 11, 2, 9, 30)
    store.poll(True)
    store.poll(True)
    assert _events()[1:] == ["뉴스 스탠스가 오래됨 (평일 5일 넘게 갱신 없음) - 중립으로 동작"]


def test_poll_disabled_today_and_setting_off(tmp_path):
    store = _store(tmp_path)
    _write(tmp_path)
    store.poll(True)
    store.set_override(True)
    store.poll(True)
    store.poll(True)
    assert _events()[1:] == ["뉴스 스탠스 오늘 끔"]
    store.poll(False)  # 설정을 끄면 이벤트 없음
    store.poll(False)
    assert len(_events()) == 2
    store.set_override(False)
    store.poll(True)  # 다시 켜면 상태가 바뀐 것
    assert _events()[2].startswith("뉴스 스탠스 갱신")


def test_poll_disabled_today_announces_only_on_entry(tmp_path):
    """오늘 끈 동안 새 스탠스가 와도 '오늘 끔'을 또 알리지 않는다 (꺼진 보기도 작성 시각을 싣게 됐다)."""
    store = _store(tmp_path)
    _write(tmp_path)
    store.set_override(True)
    assert store.poll(True).status == "disabled_today"  # 첫 poll 이 이미 꺼진 상태
    assert _events() == ["뉴스 스탠스 오늘 끔"]
    _write(tmp_path, sample_stance(created_at="2026-10-23T09:20:00+09:00"))
    _bump_mtime(tmp_path / "stance.json")  # 같은 크기라 수정 시각이 달라야 새 버전으로 알아본다
    assert store.poll(True).stance.created_at.minute == 20  # 새 버전은 화면에 보인다
    store.poll(True)
    assert _events() == ["뉴스 스탠스 오늘 끔"]
    store.poll(False)  # 설정 꺼짐으로 바뀌어도 이벤트 없음
    assert _events() == ["뉴스 스탠스 오늘 끔"]
    store.set_override(False)
    store.poll(True)
    assert len(_events()) == 2 and _events()[1].startswith("뉴스 스탠스 갱신")
    store.set_override(True)
    store.poll(True)  # 켠 뒤 다시 끄면 새 진입이라 한 번 더
    assert _events()[2] == "뉴스 스탠스 오늘 끔"


def test_poll_file_deleted_and_none_after_disabled(tmp_path):
    store = _store(tmp_path)
    store.poll(False)
    store.poll(True)  # 설정 꺼짐 → 파일 없음: 처음 보는 none 이라 이벤트 없음
    assert _events() == []
    _write(tmp_path)
    store.poll(True)
    (tmp_path / "stance.json").unlink()
    store.poll(True)
    store.poll(True)
    assert _events()[1:] == ["뉴스 스탠스 파일 없음 - 중립으로 동작"]


# ---- 끄기 상태 ---------------------------------------------------------------------------------


def test_override_expires_next_day(tmp_path):
    clock = Clock()
    store = _store(tmp_path, clock)
    assert not store.override_today()  # 파일 없음
    store.set_override(True)
    data = json.loads((tmp_path / "override.json").read_text("utf-8"))
    assert data["day"] == "2026-10-23" and data["disabled"] is True and data["at"].startswith("2026-10-23T09:30:00")
    assert store.override_today()
    clock.t = datetime(2026, 10, 23, 23, 59)
    assert store.override_today()
    clock.t = datetime(2026, 10, 24, 0, 0)  # 다음 날 자동 해제
    assert not store.override_today()
    clock.t = datetime(2026, 10, 23, 12, 0)
    store.set_override(False)  # 다시 켜기
    assert not store.override_today()
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("content", [
    b"{", b"[]", b"\xff\xfe\x00", b'{"day": 20261023, "disabled": true}',
    b'{"day": "2026-10-23", "disabled": "yes"}', b'{"day": "2026-10-23"}',
], ids=["json", "not-object", "bad-utf8", "day-type", "disabled-type", "missing"])
def test_broken_override_file_means_not_disabled(tmp_path, caplog, content):
    store = _store(tmp_path)
    (tmp_path / "override.json").write_bytes(content)
    with caplog.at_level(logging.WARNING, logger=news_stance.logger.name):
        assert store.override_today() is False
        assert store.override_today() is False  # 같은 오류는 두 번 경고하지 않는다
        assert store.view(True).status == "none"  # 끄지 않은 것으로 본다
    warns = [r for r in caplog.records if "끄기 상태 파일" in r.message]
    assert len(warns) == 1 and "override.json" in warns[0].getMessage()
    store.set_override(True)  # 고쳐 쓰면 정상
    assert store.override_today() is True
    (tmp_path / "override.json").write_bytes(content)  # 다시 깨지면 새로 경고
    store.override_today()
    assert len([r for r in caplog.records if "끄기 상태 파일" in r.message]) == 2


def test_unreadable_override_path_warns(tmp_path, caplog):
    (tmp_path / "override.json").mkdir()
    with caplog.at_level(logging.WARNING, logger=news_stance.logger.name):
        assert _store(tmp_path).override_today() is False
    assert any("끄기 상태 파일" in r.message for r in caplog.records)


def test_set_override_failure_raises_and_cleans_up(tmp_path, monkeypatch):
    store = _store(tmp_path)
    store.set_override(True)
    monkeypatch.setattr(news_stance, "_sleep", lambda s: None)

    def deny(src: Any, dst: Any) -> None:
        raise PermissionError("locked")

    monkeypatch.setattr(news_stance.os, "replace", deny)
    with pytest.raises(OSError):
        store.set_override(False)
    monkeypatch.undo()
    assert store.override_today() is True  # 예전 파일 그대로
    assert not list(tmp_path.glob("*.tmp"))


# ---- 저장 -------------------------------------------------------------------------------------


def test_write_returns_validated_stance_and_roundtrips(tmp_path):
    stance = _write(tmp_path)
    assert isinstance(stance, Stance) and stance.created_at.utcoffset() == SEOUL.utcoffset(None)
    raw_bytes = (tmp_path / "stance.json").read_bytes()
    assert raw_bytes[:3] != b"\xef\xbb\xbf" and b"\r\n" not in raw_bytes  # BOM 없음, 줄바꿈 변환 없음
    text = raw_bytes.decode("utf-8")
    assert "중동" in text and "\\u" not in text  # 한글을 그대로 (ensure_ascii=False)
    assert text.startswith("{\n") and text.endswith("}\n")  # 들여쓴 JSON
    assert parse_stance(json.loads(text), FRI_MORNING.replace(tzinfo=SEOUL)) == stance  # 다시 읽어도 같은 스탠스
    assert not list(tmp_path.glob("*.tmp"))


def test_write_creates_missing_folders(tmp_path):
    write_stance(sample_stance(), now=FRI_MORNING, path=tmp_path / "a" / "b" / "s.json", log_dir=tmp_path / "c" / "d")
    assert (tmp_path / "a" / "b" / "s.json").exists() and (tmp_path / "c" / "d").is_dir()


def test_write_appends_history_line(tmp_path):
    first = _write(tmp_path)
    second = _write(tmp_path, sample_stance(created_at="2026-10-23T09:20:00+09:00", source="manual"),
                    clock=Clock(datetime(2026, 10, 23, 9, 45, 7)))
    lines = (tmp_path / "hist" / "stance-2026-10-23.jsonl").read_text("utf-8").splitlines()
    assert len(lines) == 2
    a, b = (json.loads(x) for x in lines)
    assert set(a) == {"saved_at", "stance"}
    assert a["saved_at"] == "2026-10-23T09:30:00+09:00" and b["saved_at"] == "2026-10-23T09:45:07+09:00"
    assert a["stance"] == first.model_dump(mode="json") and b["stance"] == second.model_dump(mode="json")
    assert "중동" in lines[0]  # 한글 그대로
    # 저장 날짜(서울)가 파일 이름 - UTC 로 금요일 20:00 = 서울 토요일 05:00
    write_stance(sample_stance(), now=datetime(2026, 10, 23, 20, 0, tzinfo=timezone.utc),
                 path=tmp_path / "stance.json", log_dir=tmp_path / "hist")
    assert (tmp_path / "hist" / "stance-2026-10-24.jsonl").exists()


def test_write_defaults_use_env_paths():
    write_stance(sample_stance(), now=FRI_MORNING)
    assert stance_path().exists()
    assert (news_log_dir() / "stance-2026-10-23.jsonl").exists()
    assert stance_path().read_text("utf-8").count('"version": 1') == 1


def test_write_rejects_without_touching_file(tmp_path):
    good = _write(tmp_path)
    path, hist = tmp_path / "stance.json", tmp_path / "hist" / "stance-2026-10-23.jsonl"
    before, hist_before = path.read_bytes(), hist.read_bytes()
    with pytest.raises(StanceError):
        write_stance(sample_stance(version=2), now=FRI_MORNING, path=path, log_dir=tmp_path / "hist")
    with pytest.raises(StanceError, match="미래"):
        write_stance(sample_stance(created_at="2026-10-23T10:00:00+09:00"), now=FRI_MORNING, path=path,
                     log_dir=tmp_path / "hist")
    assert path.read_bytes() == before and hist.read_bytes() == hist_before  # 기존 정상 파일·이력 그대로
    assert not list(tmp_path.glob("*.tmp"))
    assert _store(tmp_path).view(True).stance == good


def test_write_rejection_creates_nothing(tmp_path):
    with pytest.raises(StanceError):
        write_stance({"version": 1}, now=FRI_MORNING, path=tmp_path / "x" / "s.json", log_dir=tmp_path / "h")
    assert list(tmp_path.iterdir()) == []


def test_write_retries_replace_permission_error(tmp_path, monkeypatch):
    sleeps: List[float] = []
    monkeypatch.setattr(news_stance, "_sleep", sleeps.append)
    real_replace, attempts = os.replace, []

    def flaky(src: Any, dst: Any) -> None:
        attempts.append(1)
        if len(attempts) <= 2:  # 읽는 쪽이 잠깐 파일을 열고 있다
            raise PermissionError(13, "Access is denied")
        real_replace(src, dst)

    monkeypatch.setattr(news_stance.os, "replace", flaky)
    _write(tmp_path)
    assert len(attempts) == 3 and sleeps == [0.2, 0.2]
    assert _store(tmp_path).view(True).status == "active"
    assert not list(tmp_path.glob("*.tmp"))


def test_write_gives_up_keeps_old_file(tmp_path, monkeypatch):
    old = _write(tmp_path)
    path = tmp_path / "stance.json"
    before = path.read_bytes()
    sleeps: List[float] = []
    monkeypatch.setattr(news_stance, "_sleep", sleeps.append)
    attempts: List[int] = []

    def locked(src: Any, dst: Any) -> None:
        attempts.append(1)
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(news_stance.os, "replace", locked)
    with pytest.raises(OSError):
        _write(tmp_path, sample_stance(created_at="2026-10-23T09:20:00+09:00"))
    assert len(attempts) == 5 and sleeps == [0.2] * 4  # 총 5번 시도, 사이마다 0.2초
    monkeypatch.undo()
    assert path.read_bytes() == before  # 예전 파일 그대로
    assert not list(tmp_path.glob("*.tmp"))  # 임시 파일 정리
    assert _store(tmp_path).view(True).stance == old
    # 저장하지 못한 버전은 이력에도 남기지 않는다
    assert len((tmp_path / "hist" / "stance-2026-10-23.jsonl").read_text("utf-8").splitlines()) == 1


def test_write_other_os_errors_do_not_retry(tmp_path, monkeypatch):
    sleeps: List[float] = []
    monkeypatch.setattr(news_stance, "_sleep", sleeps.append)
    attempts: List[int] = []

    def gone(src: Any, dst: Any) -> None:
        attempts.append(1)
        raise FileNotFoundError("no such dir")

    monkeypatch.setattr(news_stance.os, "replace", gone)
    with pytest.raises(FileNotFoundError):
        _write(tmp_path)
    assert len(attempts) == 1 and sleeps == []


def test_history_failure_does_not_undo_saved_stance(tmp_path, caplog):
    (tmp_path / "blocker").write_text("파일", encoding="utf-8")  # 이력 폴더 자리에 파일 → 폴더를 못 만든다
    with caplog.at_level(logging.ERROR, logger=news_stance.logger.name):
        stance = write_stance(sample_stance(), now=FRI_MORNING, path=tmp_path / "stance.json",
                              log_dir=tmp_path / "blocker" / "hist")
    assert _store(tmp_path).view(True).stance == stance  # 스탠스는 저장됨
    assert any("이력 기록 실패" in r.message for r in caplog.records)
