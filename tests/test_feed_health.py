"""시세 수집 상태 (log_analysis.feed_summary) - 합성 틱·오류 파일로 간격·공백·거부율·끊김 후보를 확인한다."""

import gzip
import json
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from strategy_builder.runtime import log_analysis as la
from strategy_builder.runtime import session_watch as sw

DAY = date(2026, 10, 19)
QUOTE = "/uapi/domestic-stock/v1/quotations/inquire-asking-price-exp-ccn"
BASE = datetime(2026, 10, 19, 9, 0, 0)


def _tick(sec: float, code: str, base: datetime = BASE) -> str:
    ts = (base + timedelta(seconds=sec)).isoformat(timespec="milliseconds")
    return json.dumps({"ts": ts, "code": code, "price": 100, "bid1": 99, "ask1": 100}) + "\n"


def _retry(ts: str, url: str = QUOTE, code: str = "EGW00201", **extra) -> str:
    msg = f"KIS 초당 호출 초과({code}) {url} - 1.0s 후 재시도 1/3"
    return json.dumps({"ts": ts, "level": "WARNING", "logger": "root", "msg": msg, **extra},
                      ensure_ascii=False) + "\n"


def _write(path: Path, lines: list) -> None:
    path.write_text("".join(lines), encoding="utf-8")


@pytest.fixture(autouse=True)
def _poll(monkeypatch):
    monkeypatch.setenv("POLL_INTERVAL_SEC", "1")
    la.clear_cache()


def _seed(d: Path) -> None:
    """A: 0,1,2,6,7 → 43초 끊김 → 50 → 700초 (세션 기록이 없어 세션 밖) → 750. B: 0.5~6.5 (뒤섞인 줄 하나) → 50.5."""
    a = [0, 1, 2, 6, 7]
    b = [0.5, 1.5, 2.5]
    lines = [_tick(s, "069500") for s in a[:3]] + [_tick(s, "114800") for s in b]
    lines += [_tick(1.0, "114800")]  # 순서가 뒤바뀐 줄 (간격으로 세지 않음)
    lines += [_tick(s, "114800") for s in (3.5, 4.5, 5.5, 6.5)] + [_tick(s, "069500") for s in a[3:]]
    lines += [_tick(50, "069500"), _tick(50.5, "114800"), _tick(750, "069500")]
    lines += ["123\n", "{broken\n", json.dumps({"ts": "bad", "code": "069500"}) + "\n",
              json.dumps({"ts": "2026-10-19T09:00:00", "price": 1}) + "\n"]
    _write(d / f"ticks-{DAY}.jsonl", lines)
    _write(d / f"errors-{DAY}.jsonl", [
        _retry("2026-10-19T09:00:03.000"),
        _retry("2026-10-19T09:30:00.000"),
        _retry("2026-10-19T10:01:00.000"),
        _retry("2026-10-19T10:02:00.000", code="EGW00215"),  # 원장 한도는 호가 조회 거부로 세지 않는다
        _retry("2026-10-19T10:03:00.000", url="/uapi/domestic-stock/v1/quotations/inquire-price",
               note="inquire-asking-price-exp-ccn"),  # 다른 경로
        json.dumps({"ts": "2026-10-19T10:04:00", "msg": f"KIS HTTP 500 {QUOTE} | EGW00201"}) + "\n",  # 최종 실패
        f'{{"msg": "EGW00201 {QUOTE}" broken\n',
    ])


def test_feed_summary_counts_intervals_gaps_rejects_and_outages(tmp_path):
    _seed(tmp_path)
    fd = la.feed_summary(tmp_path, end=DAY)
    assert fd["poll_interval"] == 1.0 and fd["tick_files"] == 1
    assert fd["ticks"] == 16 and fd["median_interval"] == 1.0
    a, b = fd["codes"]
    assert a == {"code": "069500", "ticks": 7, "median_interval": 1.0, "gaps": 2, "gap_sec": 47.0, "max_gap": 43.0,
                 "max_gap_at": "2026-10-19T09:00:07.000", "off_hours": 1}
    assert b["ticks"] == 9 and b["gaps"] == 1 and b["max_gap"] == 44.0 and b["off_hours"] == 0
    assert fd["quote_rejects"] == 3
    assert fd["reject_rate"] == pytest.approx(3 / 19)
    assert fd["by_hour"] == [{"hour": "09", "ticks": 16, "rejects": 2}, {"hour": "10", "ticks": 0, "rejects": 1}]
    # 전체 종목이 함께 멈춘 43초만 끊김 후보 (699.5초는 세션 기록이 없어 세션 밖)
    assert fd["outages"] == [{"start": "2026-10-19T09:00:07.000", "end": "2026-10-19T09:00:50.000", "sec": 43.0,
                              "on_battery": False}]
    assert fd["outages_total"] == 1
    assert fd["battery"] == {"switches": 0, "sec": 0, "outages": 0}  # 전원 이벤트 없음 (events 파일 없음)


def _event(ts: str, message: str, kind: str = "system") -> str:
    return json.dumps({"ts": ts, "kind": kind, "message": message}, ensure_ascii=False) + "\n"


# 2026-10-22: 30초 넘는 공백 6번이 모두 배터리로 돌던 때 - 충전기가 빠지고 40초~1분 뒤 Wi-Fi 가 끊겼다
def test_feed_summary_marks_outages_while_on_battery(tmp_path):
    _seed(tmp_path)
    batt = f"{sw.POWER_BATTERY_MSG} (잔량 40%) - 충전기를 연결하세요"
    _write(tmp_path / f"events-{DAY}.jsonl", [
        _event("2026-10-19T08:59:00", "세션 시작 (실전)"),
        _event("2026-10-19T09:00:05", batt),          # 09:00:07 부터의 43초 끊김은 배터리일 때
        _event("2026-10-19T09:00:06", batt),          # 같은 구간 안의 중복은 한 번으로
        _event("2026-10-19T09:01:05", f"{sw.POWER_AC_MSG} - 배터리 경고를 내립니다"),
        _event("2026-10-19T09:05:00", "세션 종료 (stopped)"),  # 700초 간격(09:00:50~09:12:30) 사이에 다시 시작 - 세션 밖
        _event("2026-10-19T09:12:00", "세션 시작 (실전)"),
        "{broken\n", json.dumps({"ts": "bad", "message": batt}) + "\n",
        _event("2026-10-19T14:00:00", batt),          # 끝(충전기 연결·세션 종료)이 없으면 그날 마지막 이벤트까지
        _event("2026-10-19T14:10:00", "KIS 연결 끊김 (DNS 실패) - 시세·주문이 멈춰 있습니다"),
    ])
    fd = la.feed_summary(tmp_path, end=DAY)
    assert fd["outages"][0]["on_battery"] is True
    assert fd["battery"] == {"switches": 2, "sec": 60 + 600, "outages": 1}
    md = "\n".join(la.render_feed_markdown(fd))
    assert "- 배터리로 동작: 2번 · 합계 11분 (전원 이벤트 기준)" in md
    assert "- 09:00:07 ~ 09:00:50 (43초) · 배터리" in md
    out = la._feed_suggestions(fd)
    assert "(네트워크 끊김 후보, 최장 43초 09:00:07부터 · 배터리)" in out[-2]
    assert "장중 배터리로 2번 바뀜 (합계 11분, 30초 넘는 시세 공백 1번 중 1번이 배터리일 때)" in out[-1]
    assert "충전기를 연결" in out[-1]


def test_feed_summary_battery_interval_ends_at_session_end(tmp_path):
    _write(tmp_path / f"ticks-{DAY}.jsonl", [_tick(0, "069500"), _tick(100, "069500")])  # 09:00:00 → 100초 끊김
    _write(tmp_path / f"events-{DAY}.jsonl", [
        _event("2026-10-19T08:50:00", f"{sw.POWER_BATTERY_MSG} - 충전기를 연결하세요"),
        _event("2026-10-19T08:55:00", "세션 종료 (stopped)"),  # 배터리 구간이 끝난 뒤의 끊김
        _event("2026-10-19T08:56:00", f"{sw.POWER_AC_MSG} - 배터리 경고를 내립니다"),  # 구간 밖 (무시)
    ])
    fd = la.feed_summary(tmp_path, end=DAY)
    assert fd["battery"] == {"switches": 1, "sec": 300, "outages": 0}
    assert fd["outages"][0]["on_battery"] is False


def _long_gap_ticks(base: datetime = BASE) -> list:
    """두 종목이 09:00:02.5 뒤 3,677.5초 함께 멈췄다가 10:01:20 부터 다시 온다 (시각 순)."""
    ticks = sorted([(s, "069500") for s in (0, 1, 2, 3680, 3681)]
                   + [(s, "114800") for s in (0.5, 1.5, 2.5, 3680.5, 3681.5)])
    return [_tick(s, code, base) for s, code in ticks]


# 2026-10-27 실전: 봇이 돌던 중 Wi-Fi 가 61분 끊겼는데(충전 중) 600초 넘는 간격을 모두 장 밖으로 빼서
# 끊김 목록·조치 제안에서 사라지고 '공백 5번 중 5번이 배터리' 로 나왔다
def test_long_gap_inside_one_session_is_an_outage(tmp_path):
    _write(tmp_path / f"ticks-{DAY}.jsonl", _long_gap_ticks())
    _write(tmp_path / f"events-{DAY}.jsonl", [
        _event("2026-10-19T08:59:00", "세션 시작 (실전)"),
        _event("2026-10-19T09:00:30", "KIS 연결 끊김 (응답 시간 초과 - KIS 서버 지연 또는 네트워크) 09:00:30부터"),
        _event("2026-10-19T09:30:00", "세션 시작 잔고 확인 실패 - 종목별로 확인될 때까지 신규 매수 보류"),  # 경계 아님
    ])
    fd = la.feed_summary(tmp_path, end=DAY)
    a, b = fd["codes"]
    assert (a["gaps"], a["gap_sec"], a["max_gap"], a["max_gap_at"], a["off_hours"]) == (
        1, 3678.0, 3678.0, "2026-10-19T09:00:02.000", 0)
    assert (b["gaps"], b["max_gap"], b["off_hours"]) == (1, 3678.0, 0)
    long = {"start": "2026-10-19T09:00:02.500", "end": "2026-10-19T10:01:20.000", "sec": 3677.5, "on_battery": False}
    assert fd["outages"] == [long] and fd["outages_total"] == 1 and fd["outage_max"] == long
    md = "\n".join(la.render_feed_markdown(fd))
    assert "- 09:00:02 ~ 10:01:20 (3677.5초)" in md
    assert "600초 넘는 간격은 그사이 세션이 멈췄을 때만 제외" in md and "| 세션 밖 제외 |" in md
    out = la._feed_suggestions(fd)
    assert len(out) == 1 and "30초 넘는 시세 공백 1번 (네트워크 끊김 후보, 최장 61분 17초 09:00:02부터)" in out[0]
    assert "최장 61분 17초 10-19 09:00:02부터)" in la._feed_suggestions(fd, multi_day=True)[0]


def test_long_gap_across_session_restart_is_off_hours(tmp_path):
    _write(tmp_path / f"ticks-{DAY}.jsonl", _long_gap_ticks())
    _write(tmp_path / f"events-{DAY}.jsonl", [
        _event("2026-10-19T08:59:00", "세션 시작 (실전)"),
        _event("2026-10-19T09:00:03", "세션 종료 (stopped)"),
        _event("2026-10-19T10:01:19", "세션 시작 (실전)"),
    ])
    fd = la.feed_summary(tmp_path, end=DAY)
    assert [(c["gaps"], c["off_hours"]) for c in fd["codes"]] == [(0, 1), (0, 1)]
    assert fd["outages"] == [] and fd["outages_total"] == 0 and fd["outage_max"] is None


def test_long_gap_rule_uses_each_days_session_records(tmp_path):
    d1 = DAY - timedelta(days=1)
    _write(tmp_path / f"ticks-{d1}.jsonl", _long_gap_ticks(datetime(2026, 10, 18, 9, 0, 0)))
    _write(tmp_path / f"events-{d1}.jsonl", [_event("2026-10-18T08:59:00", "세션 시작 (실전)")])
    _write(tmp_path / f"ticks-{DAY}.jsonl", _long_gap_ticks())  # 그날 세션 기록(events)이 없으면 예전처럼 세션 밖
    fd = la.feed_summary(tmp_path, days=2, end=DAY)
    assert fd["outages_total"] == 1 and fd["outages"][0]["start"].startswith("2026-10-18")
    assert [(c["gaps"], c["off_hours"]) for c in fd["codes"]] == [(1, 1), (1, 1)]


def test_feed_summary_reads_gz_and_does_not_bridge_days(tmp_path):
    d1, d2 = DAY - timedelta(days=1), DAY
    base1 = datetime(2026, 10, 18, 15, 0, 0)
    _write(tmp_path / f"ticks-{d1}.jsonl", [_tick(s, "069500", base1) for s in (0, 1)])
    with gzip.open(tmp_path / f"ticks-{d2}.jsonl.gz", "wt", encoding="utf-8") as f:
        f.writelines(_tick(s, "069500") for s in (0, 1, 2))
    fd = la.feed_summary(tmp_path, days=3, end=d2, poll_interval=2.0)
    assert fd["tick_files"] == 2 and fd["ticks"] == 5 and fd["poll_interval"] == 2.0
    c = fd["codes"][0]
    assert c["off_hours"] == 0 and c["gaps"] == 0 and c["max_gap_at"] is None  # 밤사이 간격을 잇지 않는다
    assert fd["reject_rate"] == 0.0 and fd["outages_total"] == 0
    md = "\n".join(la.render_feed_markdown(fd, multi_day=True))
    assert "| 069500 | 5 | 1.0 | 0 | 0 | 0 | - | 0 |" in md and "없음" in md


def test_feed_summary_rejects_without_ticks(tmp_path):
    # 폴링 없는 계좌(자산배분)의 재조정 호가 조회 재시도 1건이 '거부율 100% → 간격을 늘리세요' 로 떴다 (2026-11-19 실전)
    _write(tmp_path / f"errors-{DAY}.jsonl", [_retry("2026-10-19T09:00:03.000")])
    fd = la.feed_summary(tmp_path, end=DAY)
    assert fd["ticks"] == 0 and fd["codes"] == [] and fd["median_interval"] is None
    assert fd["quote_rejects"] == 1 and fd["reject_rate"] is None
    md = la.render_feed_markdown(fd)
    assert md[-1] == "틱 기록 없음 (ticks-날짜.jsonl) · 호가 조회 초당 호출 초과 1건 - 틱이 없어 거부율은 내지 않음"
    assert "100.0%" not in "\n".join(md)
    assert la._feed_suggestions(fd) == []


def test_feed_summary_empty_dir(tmp_path):
    fd = la.feed_summary(tmp_path, end=DAY)
    assert fd["ticks"] == 0 and fd["reject_rate"] is None and fd["by_hour"] == []
    assert la.render_feed_markdown(fd)[-1].startswith("틱 기록 없음")
    assert la._feed_suggestions(fd) == []


def test_hist_median():
    assert la._hist_median(Counter()) is None
    assert la._hist_median(Counter({100: 1, 200: 1})) == 1.5
    assert la._hist_median(Counter({100: 2, 300: 1})) == 1.0
    assert la._hist_median(Counter({300: 1, 100: 1, 200: 1})) == 2.0


def test_outage_list_is_capped_and_rendered(tmp_path):
    _write(tmp_path / f"ticks-{DAY}.jsonl", [_tick(i * 31, "069500") for i in range(la._FEED_OUTAGE_LIST_MAX + 3)])
    fd = la.feed_summary(tmp_path, end=DAY)
    assert fd["outages_total"] == la._FEED_OUTAGE_LIST_MAX + 2
    assert len(fd["outages"]) == la._FEED_OUTAGE_LIST_MAX
    md = la.render_feed_markdown(fd)
    assert "- 09:00:00 ~ 09:00:31 (31초)" in md and md[-1] == "- … 외 2건"
    md2 = la.render_feed_markdown(fd, multi_day=True)
    assert "- 10-19 09:00:00 ~ 10-19 09:00:31 (31초)" in md2


def test_feed_suggestions_reject_rate_slow_interval_and_outage(tmp_path):
    _seed(tmp_path)
    out = la._feed_suggestions(la.feed_summary(tmp_path, end=DAY))
    assert len(out) == 2
    assert "거부율 15.8%" in out[0] and "KIS_MIN_INTERVAL_REAL" in out[0] and "KIS_MIN_INTERVAL_DEMO" in out[0]
    assert "30초 넘는 시세 공백 1번" in out[1]

    slow = tmp_path / "slow"
    slow.mkdir()
    _write(slow / f"ticks-{DAY}.jsonl", [_tick(i * 2, "069500") for i in range(100)])
    _write(slow / f"errors-{DAY}.jsonl", [_retry("2026-10-19T09:00:03.000")])  # 1/101 < 5%
    out = la._feed_suggestions(la.feed_summary(slow, end=DAY))
    assert len(out) == 1 and "틱 간격 중앙값 2.00초" in out[0] and "`POLL_INTERVAL_SEC`(1초)" in out[0]


def test_analyze_includes_feed_only_for_reports(tmp_path):
    _seed(tmp_path)
    assert "feed" not in la.analyze(tmp_path, end=DAY)  # 대시보드 폴링 요약은 틱 파일을 읽지 않는다
    r = la.analyze(tmp_path, end=DAY, feed=True)
    assert r["feed"]["ticks"] == 16
    assert any("거부율" in s for s in r["suggestions"])
    assert "feed" not in la.analyze(tmp_path, end=DAY, shadow=True, feed=False)
    rep = la.analyze(tmp_path, end=DAY, shadow=True)
    assert "feed" in rep
    md = la.render_markdown(rep)
    assert "## 시세 수집 상태" in md and "| 069500 | 7 | 1.0 | 2 | 47 | 43 | 09:00:07 | 1 |" in md
    assert md.index("## KIS API 실패") < md.index("## 시세 수집 상태") < md.index("## 시그널 검토")


def test_report_without_feed_problems_says_nothing_special(tmp_path):
    _write(tmp_path / f"ticks-{DAY}.jsonl", [_tick(i, "069500") for i in range(10)])
    r = la.analyze(tmp_path, end=DAY, feed=True)
    assert r["suggestions"] == ["🟢 특이사항 없음"]
