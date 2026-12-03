"""main.run_session 의 자산배분 분기·run_bot 의 낙폭 정지·일일 보고서 절 (가짜 브로커, KIS 호출 없음)."""

from __future__ import annotations

import asyncio
import json
from datetime import date

import pytest

import main
from strategy_builder.runtime import BOT_STATE, session_watch
from strategy_builder.runtime import alloc_runner as ar
from strategy_builder.runtime.alloc_report import alloc_section
from strategy_builder.runtime.alloc_state import AllocState
from strategy_builder.runtime.logfiles import resolve_log_dir
from strategy_builder.strategies.allocation import AllocLimits, AllocParams
from strategy_builder.strategies.news import NewsLimits
from tests.test_alloc_runner import DEF, OIL, A, B, FakeBroker, _series
from tests.test_alloc_session import Market, _OvernightMarket


def _setup(monkeypatch, fake: FakeBroker, market: Market, closed: list) -> None:
    async def opened(stop_event=None):
        return True

    monkeypatch.setattr(main, "STRATEGY", "alloc")
    monkeypatch.setattr(main, "ENV_DV", "demo")
    monkeypatch.setattr(main, "ALLOC_PARAMS", AllocParams(assets=(A, B)))
    monkeypatch.setattr(main, "ALLOC_LIMITS", AllocLimits(dry_run=False))
    monkeypatch.setattr(main, "ALLOC_TICK_SEC", 0)
    monkeypatch.setattr(main, "_alloc_broker_factory", lambda executor: fake)
    monkeypatch.setattr(main, "_alloc_clock", market.now)
    monkeypatch.setattr(main, "is_market_open", market.market_open)
    monkeypatch.setattr(main, "wait_until_market_open", opened)
    monkeypatch.setattr(main, "close_of_day", lambda day=None: closed.append(1))
    monkeypatch.setattr(ar, "FILL_WAIT_SEC", 0)
    BOT_STATE.reset()


def test_run_session_alloc_rebalances_and_closes_day(monkeypatch):
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    fake.closes = {A: _series(), B: _series()}
    closed: list = []
    _setup(monkeypatch, fake, Market("15:09:58", "15:10:30", 2), closed)
    reason = asyncio.run(main.run_session(asyncio.Event()))
    assert reason == "market_closed" and closed == [1]
    assert fake.qty[A] > 0 and fake.qty[B] > 0
    snap = BOT_STATE.snapshot()
    assert snap["strategy"] == "alloc" and snap["alloc"]["last_result"]["status"] in ("done", "partial")
    msgs = [e["message"] for e in snap["events"]]
    assert msgs[0] == "세션 종료 (market_closed)" and any(m.startswith("세션 시작 (모의, 자산배분") for m in msgs)
    f = resolve_log_dir() / f"alloc-{date.today().isoformat()}.jsonl"
    kinds = [json.loads(x)["kind"] for x in f.read_text("utf-8").splitlines()]
    assert "plan" in kinds and "result" in kinds
    assert main._active_kill_switch is None


def test_run_session_alloc_stopped_before_open(monkeypatch):
    async def never(stop_event=None):
        return False

    fake = FakeBroker({}, 1, {A: 1, B: 1})
    closed: list = []
    _setup(monkeypatch, fake, Market("08:00:00", "08:00:01", 1), closed)
    monkeypatch.setattr(main, "wait_until_market_open", never)
    assert asyncio.run(main.run_session(asyncio.Event())) == "stopped" and closed == []


def test_run_session_alloc_close_of_day_failure_is_logged(monkeypatch, caplog):
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    fake.closes = {A: _series(), B: _series()}
    _setup(monkeypatch, fake, Market("15:09:58", "15:10:30", 2), [])

    def boom(day=None) -> None:
        raise RuntimeError("보고서 실패")

    monkeypatch.setattr(main, "close_of_day", boom)
    with caplog.at_level("ERROR"):
        assert asyncio.run(main.run_session(asyncio.Event())) == "market_closed"
    assert "장 마감 정리(체결 내역·보고서) 실패" in caplog.text
    assert BOT_STATE.snapshot()["events"][0]["message"] == "세션 종료 (market_closed)"


def test_run_session_alloc_error_skips_close_of_day(monkeypatch):
    fake = FakeBroker({}, 1, {A: 1, B: 1})
    closed: list = []
    _setup(monkeypatch, fake, Market("10:00:00", "10:00:10", 2), closed)

    async def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(ar, "run_alloc_session", boom)
    try:
        asyncio.run(main.run_session(asyncio.Event()))
    except RuntimeError:
        pass
    assert closed == [] and BOT_STATE.snapshot()["events"][0]["message"] == "세션 종료 (error)"


def test_run_session_alloc_overnight_wake_closes_previous_day(monkeypatch):
    """15:04 대기 → 다음 날 09:05 깸: 전날 세션을 끝내고 마감 정리(체결 내역·보고서)는 세션 날짜(전날)로 (§2-41)."""
    fake = FakeBroker({}, 1_000_000, {A: 100_000, B: 100_000})
    fake.closes = {A: _series(), B: _series()}
    days: list = []
    _setup(monkeypatch, fake, _OvernightMarket("15:04:00", "15:30:00", 30), [])
    monkeypatch.setattr(main, "close_of_day", lambda day=None: days.append(day))
    assert asyncio.run(main.run_session(asyncio.Event())) == "market_closed"
    assert days == [date(2026, 10, 22)] and main._session_day == date(2026, 10, 22)
    assert fake.qty.get(A, 0) == 0 and fake.qty.get(B, 0) == 0  # 다음 날 전날 계획으로 사지 않았다


def test_run_bot_waits_from_session_day_after_overnight_session(monkeypatch):
    """세션이 다음 날 아침에 끝나도(밤새 대기) 그날 세션을 건너뛰지 않는다 - 마감 뒤 대기는 세션 날짜 기준 (§2-41)."""
    days = iter([date(2026, 10, 23), date(2026, 10, 23), date(2026, 10, 24)])

    class FakeDate(date):
        @classmethod
        def today(cls):
            return next(days)

    async def auth_ok(svr, stop_event):
        return True

    sleeps: list = []

    async def fast(ev, sec):
        sleeps.append(sec)
        return ev.is_set()

    reasons = iter(["market_closed", "stopped"])

    async def session(stop_event):
        main._session_day = date(2026, 10, 22)  # 자산배분 세션이 정한 세션 날짜 (밤새 대기 뒤 10/23 아침에 끝남)
        return next(reasons)

    monkeypatch.setattr(main, "ENV_DV", "demo")
    monkeypatch.setattr(main, "_auth_with_retry", auth_ok)
    monkeypatch.setattr(main, "_sleep_or_stop", fast)
    monkeypatch.setattr(main, "date", FakeDate)
    monkeypatch.setattr(main, "run_session", session)
    assert asyncio.run(main.run_bot(asyncio.Event(), daily=True)) == "stopped"
    assert sleeps == []  # 10/23 이 이미 세션 날짜(10/22)와 달라 기다리지 않고 바로 다음 세션


def test_close_of_day_uses_given_session_day(monkeypatch):
    """마감 정리가 받은 날짜로 체결 내역을 받고 그날 보고서를 쓴다 (밤새 대기 뒤 아침에 끝난 세션)."""
    seen: dict = {}
    monkeypatch.setattr(main, "record_fills", lambda env, fetch, day=None: seen.setdefault("fills", day) and False)
    monkeypatch.setattr(main, "write_daily_report", lambda day=None: seen.setdefault("report", day))
    main.close_of_day(date(2026, 10, 22))
    assert seen == {"fills": date(2026, 10, 22), "report": date(2026, 10, 22)}


def test_write_daily_report_for_given_day(monkeypatch):
    log_dir = resolve_log_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "alloc-2026-10-22.jsonl").write_text(
        json.dumps({"kind": "result", "status": "none", "budget": 1, "equity": 1, "held": {}, "target": {}}) + "\n",
        encoding="utf-8")
    main.write_daily_report(date(2026, 10, 22))
    report = log_dir / "reports" / "report-2026-10-22.md"
    assert report.read_text(encoding="utf-8").count("## 자산배분") == 1


def test_run_bot_stops_on_drawdown_halt(monkeypatch):
    async def auth_ok(svr, stop_event):
        return True

    async def halted(stop_event):
        return "drawdown_halt"

    monkeypatch.setattr(main, "ENV_DV", "demo")
    monkeypatch.setattr(main, "_auth_with_retry", auth_ok)
    monkeypatch.setattr(main, "run_session", halted)
    assert asyncio.run(main.run_bot(asyncio.Event(), daily=True)) == "drawdown_halt"
    assert BOT_STATE.status == "drawdown_halt"


def test_alloc_report_section(tmp_path):
    day = date(2026, 10, 22)
    assert alloc_section(tmp_path, day) is None
    rows = [
        {"kind": "plan", "weights": {A: 0.25, B: 0.0}, "scores": {A: 1.0, B: 0.0}, "names": {A: "KODEX 200", B: "나스닥"},
         "last_bar": "2026-10-21", "params": {"signal": "ma120"}},
        {"kind": "order", "code": A, "side": "BUY", "qty": 2, "price": 100_005, "ok": True},
        {"kind": "order", "code": A, "side": "BUY", "qty": 1, "price": 100_005, "ok": False},
        {"kind": "result", "status": "partial", "budget": 1_000_000, "equity": 1_000_000, "held": {A: 0, B: 0},
         "target": {A: 2, B: 0}, "after": {A: 2, B: 0}, "notes": {A: "1회 주문 상한"}},
        {"kind": "halt", "reason": "낙폭 16% ≥ 한도 15%"},
    ]
    (tmp_path / "alloc-2026-10-22.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n{broken", encoding="utf-8")
    text = alloc_section(tmp_path, day)
    assert text.startswith("## 자산배분")
    assert "ma120" in text and "KODEX 200 25%" in text and "partial" in text
    assert "| KODEX 200 | 2 | 0 | 2 |" in text and "주문 2건 (실패 1)" in text and "낙폭 16%" in text


def test_report_rotation_plan_line(tmp_path):
    """rotation 계획 줄은 결정일·순위를 보이고, ma120 줄은 지금 문구 그대로다."""
    day = date(2026, 11, 2)
    path = tmp_path / "alloc-2026-11-02.jsonl"

    def section(row: dict) -> str:
        path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
        return alloc_section(tmp_path, day)

    text = section({"kind": "plan", "signal": "rotation", "decided_on": "2026-10-30", "last_bar": "2026-11-01",
                    "weights": {A: 0.5, B: 0.5}, "names": {A: "KODEX 200", B: "나스닥"}, "rank": {A: 1, B: 2},
                    "momentum": {A: {"blend": 0.0307}, B: {"blend": 0.02}}, "scores": {A: 0.0307, B: 0.02},
                    "params": {"signal": "rotation"}})
    assert "결정 2026-10-30" in text and "순위 " in text
    assert "- 계획 (rotation, 2026-11-01 종가 · 결정 2026-10-30): KODEX 200 50%, 나스닥 50% · 순위 KODEX 200 3.1%, 나스닥 2.0%" in text
    text = section({"kind": "plan", "weights": {A: 0.25}, "names": {A: "KODEX 200"}, "last_bar": "2026-10-21",
                    "params": {"signal": "ma120"}})
    assert "- 계획 (ma120, 2026-10-21 종가): KODEX 200 25%" in text and "순위" not in text


def test_section_shows_close_sma_and_quote_prices(tmp_path):
    """계획에 종가·120일선이 있으면 '- 종가 vs 120일선' 줄, 결과에 가격이 있으면 표 끝에 '재조정 중간가' 칸.

    예전 기록(필드 없음)은 예전 모습 그대로 - 다른 절 테스트가 본다.
    """
    gold = "132030"
    rows = [{"kind": "plan", "weights": {A: 0.0, B: 0.0}, "names": {A: "KODEX 200", B: "나스닥", gold: "골드"},
             "last_bar": "2026-11-24", "params": {"signal": "ma120"},
             "close": {A: 76210.0, B: 155220.0, gold: "?"}, "sma120": {A: 108267.05, B: None, gold: 2.0}},
            {"kind": "result", "status": "none", "budget": 1_000_000, "equity": 1_000_000, "held": {A: 0, B: 0, gold: 0},
             "target": {A: 0, B: 0, gold: 1}, "prices": {A: 76212.5, gold: 19815.0}}]
    (tmp_path / "alloc-2026-11-25.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    text = alloc_section(tmp_path, date(2026, 11, 25))
    assert ("- 종가 vs 120일선 (2026-11-24 종가): KODEX 200 76,210 / 108,267 (-29.6%), 나스닥 155,220 / -, 골드 ? / 2"
            in text)
    assert "| 종목 | 목표 주 | 전 | 후 | 재조정 중간가 | 비고 |" in text
    assert "| KODEX 200 | 0 | 0 | - | 76,212.5 |  |" in text
    assert "| 골드 | 1 | 0 | - | 19,815 | 폭 안 (차이 2.0%p) |" in text  # 계획에 폭이 없으면 차이만
    assert "| 나스닥 | 0 | 0 | - | - |  |" in text  # 호가가 없어 건너뛴 종목


def test_section_says_why_no_order(tmp_path):
    """주문 없음의 이유를 종목마다 '비고' 칸에 - 12/1 처럼 금 목표 1주·보유 0 인데 표만으로는 왜 안 샀는지 몰랐다.

    목표 ≠ 보유인데 결과가 none 이면 재조정 폭 안(현재와 목표 비중 차이), 비중은 있는데 목표 0주면 1주 값 미만.
    """
    gold, sat, wti = "132030", "449450", "261220"
    rows = [{"kind": "plan", "weights": {A: 0.0, gold: 0.0}, "names": {A: "KODEX 200", gold: "골드"},
             "last_bar": "2026-11-30", "params": {"signal": "ma120", "band": 5.0}},
            {"kind": "result", "status": "none", "budget": 1_000_000, "equity": 1_000_000,
             "held": {A: 0, gold: 0, sat: 0, wti: 0}, "target": {A: 0, gold: 1, sat: 0, wti: 0},
             "weights": {A: 0.0, gold: 0.02125, sat: 0.023, wti: 0.01625},
             "prices": {A: 83265.0, gold: 20237.5, sat: 34565.0, wti: 25082.5}}]
    (tmp_path / "alloc-2026-12-01.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    text = alloc_section(tmp_path, date(2026, 12, 1))
    assert "| KODEX 200 | 0 | 0 | - | 83,265 |  |" in text  # 비중 0 - 할 말 없음
    assert "| 골드 | 1 | 0 | - | 20,237.5 | 폭 5%p 안 (차이 2.0%p) |" in text
    assert "| PLUS K방산 | 0 | 0 | - | 34,565 | 1주 미만 (23,000원 < 34,565원) |" in text
    assert "| KODEX WTI원유선물(H) | 0 | 0 | - | 25,082.5 | 1주 미만 (16,250원 < 25,082.5원) |" in text


def test_section_no_reason_when_rebalanced(tmp_path):
    """재조정한 날(done)은 목표와 전이 달라도 '폭 안'이라 쓰지 않는다."""
    gold = "132030"
    rows = [{"kind": "result", "status": "done", "budget": 1000000, "equity": 1000000, "held": {gold: 0},
             "target": {gold: 3}, "after": {gold: 3}, "weights": {gold: 0.06}, "prices": {gold: 20000.0}}]
    (tmp_path / "alloc-2026-12-01.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    text = alloc_section(tmp_path, date(2026, 12, 1))
    assert "| 132030 | 3 | 0 | 3 | 20,000 |  |" in text  # 계획이 없어 이름표 없음


def test_section_shows_over_fill_and_round_notes(tmp_path):
    """주문 라운드의 목표보다 더 체결·막힌 사유를 보인다 - 모의 12/2 K방산 2주(목표 1)는 표 '후' 칸으로만 보였다."""
    rows = [{"kind": "result", "status": "partial", "budget": 1000000, "equity": 1000000, "held": {DEF: 0, OIL: 0},
             "target": {DEF: 1, OIL: 1}, "after": {DEF: 2, OIL: 0}, "prices": {DEF: 34787.5, OIL: 26117.5},
             "sell": {"notes": {}, "over": {}},
             "buy": {"notes": {OIL: "접수된 주문이 체결·미체결에 안 보임"}, "over": {DEF: 1}}}]
    (tmp_path / "alloc-2026-12-02.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                                                     encoding="utf-8")
    text = alloc_section(tmp_path, date(2026, 12, 2))
    assert "- **목표보다 더 체결** (매수): PLUS K방산 1주 - 계좌 확인" in text
    assert "- KODEX WTI원유선물(H) (매수): 접수된 주문이 체결·미체결에 안 보임" in text
    assert "(매도)" not in text


def test_section_shows_stance_line(tmp_path):
    """stance 줄이 있으면 '- 뉴스 스탠스 [상태]: 조정 또는 사유 (사건: id들)' 한 줄, 위성은 이름표로 보인다."""
    day = date(2026, 10, 22)
    path = tmp_path / "alloc-2026-10-22.jsonl"

    def section(*rows: dict) -> str:
        lines = [json.dumps(r, ensure_ascii=False) for r in rows] + ["[1, 2]"]  # 객체가 아닌 줄은 건너뜀
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return alloc_section(tmp_path, day)

    stance = {"kind": "stance", "status": "active", "reason": "", "tilt": "골드 +4.9%p, PLUS K방산 3.9%",
              "events": ["mideast", "fed"]}
    result = {"kind": "result", "status": "done", "budget": 1_000_000, "equity": 1_000_000, "held": {DEF: 0},
              "target": {DEF: 4}, "after": {DEF: 4}}
    text = section(stance, result)
    assert "- 뉴스 스탠스 [active]: 골드 +4.9%p, PLUS K방산 3.9% (사건: mideast, fed)" in text
    assert "| PLUS K방산 | 4 | 0 | 4 |" in text
    text = section({**stance, "status": "active", "tilt": "", "reason": "비중 검사 실패 - 기본 비중으로 재조정: x"})
    assert "- 뉴스 스탠스 [active]: 비중 검사 실패 - 기본 비중으로 재조정: x (사건: mideast, fed)" in text
    text = section({"kind": "stance", "status": "none", "reason": "", "tilt": "", "events": []})
    assert "- 뉴스 스탠스 [none]: 적용 안 함 - 기본 비중 (사건: 없음)" in text
    assert "뉴스 스탠스" not in section(result)


def test_section_shows_peak_rebase_line(tmp_path):
    """peak_rebase 기록마다 '- 낙폭 고점 조정 (뉴스 스탠스 설정 켬|끔): 예전 → 새원' (고점을 비웠으면 '없음')."""
    rows = [{"kind": "peak_rebase", "enabled": False, "old_peak": 1_100_000, "new_peak": 990_000.0},
            {"kind": "peak_rebase", "enabled": True, "old_peak": 990_000.0, "new_peak": 1_100_000.0},
            {"kind": "peak_rebase", "enabled": False, "old_peak": 110_000, "new_peak": None},
            {"kind": "peak_rebase", "enabled": True, "old_peak": "?", "new_peak": True}]  # 숫자가 아니면 그대로 보인다
    (tmp_path / "alloc-2026-10-22.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    text = alloc_section(tmp_path, date(2026, 10, 22))
    assert "- 낙폭 고점 조정 (뉴스 스탠스 설정 끔): 1,100,000 → 990,000원" in text
    assert "- 낙폭 고점 조정 (뉴스 스탠스 설정 켬): 990,000 → 1,100,000원" in text
    assert "- 낙폭 고점 조정 (뉴스 스탠스 설정 끔): 110,000원 → 없음 (다음 측정값이 고점)" in text
    assert "- 낙폭 고점 조정 (뉴스 스탠스 설정 켬): ? → True원" in text


def test_section_tolerates_cut_line_and_broken_fields(tmp_path):
    """강제 종료로 한글 중간에서 잘린 줄(UnicodeDecodeError)·숫자가 아닌 예산(TypeError)·dict 가 아닌 필드도 절을 만든다
    (2026-11-20 코드 리뷰: 기록 한 줄 때문에 그날 보고서 전체가 저장되지 않았다)."""
    rows = [{"kind": "plan", "weights": {A: 0.25, B: None}, "names": [A], "params": "ma120", "last_bar": "2026-10-21"},
            {"kind": "stance", "status": "active", "events": 3},
            {"kind": "result", "status": "done", "budget": None, "equity": "?", "target": [A], "held": None,
             "notes": "x"}]
    good = "".join(json.dumps(r) + "\n" for r in rows).encode("utf-8")
    cut = json.dumps({"kind": "order", "reason": "재조정"}, ensure_ascii=False).encode("utf-8")[:-3]  # '정' 가운데서 잘림
    (tmp_path / "alloc-2026-10-22.jsonl").write_bytes(good + cut + b"\n")
    text = alloc_section(tmp_path, date(2026, 10, 22))
    assert f"- 계획 (, 2026-10-21 종가): {A} 25%, {B} None" in text
    assert "- 뉴스 스탠스 [active]: 적용 안 함 - 기본 비중 (사건: 3)" in text
    assert "- 재조정 [done]: 예산 None원, 자산 ?원" in text
    assert "주문" not in text and "| 종목 |" not in text  # 잘린 줄(주문)은 건너뛰고, 목표가 dict 가 아니면 표 없음


def test_alloc_session_starts_from_flag_peak_was_measured_under(monkeypatch):
    """세션 사이(봇 정지 중·자정 재시작)에 설정을 껐으면 새 실행기는 상태 파일의 '고점을 잰 설정'(켬)에서 시작하고,
    첫 계좌 조회(실제로는 to_thread) 때 위성 몫만큼 고점을 낮추며 바꾼다 - 가짜 낙폭으로 청산하지 않는다."""
    fake = FakeBroker({A: 25, DEF: 10}, 650_000, {A: 10_000, B: 10_000, DEF: 10_000})  # 총평가 100만, 위성 10만
    _setup(monkeypatch, fake, Market("10:00:00", "10:00:10", 2), [])
    monkeypatch.setattr(main, "NEWS_ENABLED", False)
    AllocState().update_peak(1_100_000, "2026-10-20", True)  # 켬 세션이 위성 포함으로 잰 고점 (경로는 conftest 임시)
    seen: dict = {}

    async def fake_session(runner, stop_event, kill_event, *, market_open, now, refresh, on_tick, tick_sec):
        seen.update(created=(runner.news_enabled, runner.news_enabled_wanted))
        seen.update(halted=runner.check_drawdown())
        seen.update(after=(runner.news_enabled, runner.state.peak, runner.state.peak_news_enabled))
        return "stopped"

    monkeypatch.setattr(ar, "run_alloc_session", fake_session)
    assert asyncio.run(main.run_session(asyncio.Event())) == "stopped"
    assert seen["created"] == (True, False) and seen["halted"] is False and fake.placed() == []
    assert seen["after"] == (False, pytest.approx(990_000), False)
    assert AllocState().load().peak_news_enabled is False


def test_alloc_session_passes_news_source_and_limits(monkeypatch):
    """세션이 실행기에 그때 스탠스를 읽는 소스·설정 한도(refresh)를 넣고, 루프마다 _poll_news 를 부른다."""
    fake = FakeBroker({}, 1, {A: 1, B: 1})
    _setup(monkeypatch, fake, Market("10:00:00", "10:00:10", 2), [])
    monkeypatch.setattr(main, "NEWS_LIMITS", NewsLimits(tilt_max_pct=3.0))
    monkeypatch.setattr(main, "NEWS_ENABLED", False)
    polls: list = []
    monkeypatch.setattr(main, "_poll_news", lambda force=False: polls.append(force))
    seen: dict = {}

    async def fake_session(runner, stop_event, kill_event, *, market_open, now, refresh, on_tick, tick_sec):
        seen.update(created=(runner.news_enabled, runner.news_limits, runner.universe()))
        refresh(runner)
        on_tick()
        seen.update(limits=runner.news_limits, view=runner.stance())
        monkeypatch.setattr(main, "NEWS_ENABLED", True)  # 소스는 부를 때의 설정을 읽는다
        seen.update(later=runner.stance())
        n_acct = fake.calls.count(("account",))
        refresh(runner)  # 설정을 켜면 남겨 두기만 하고 (이벤트 루프에서 계좌를 읽지 않는다)
        seen.update(requested=(runner.news_enabled, runner.news_enabled_wanted,
                               fake.calls.count(("account",)) - n_acct))
        runner.check_drawdown()  # 계좌를 읽는 다음 판단부터 위성이 대상 종목 (실제로는 to_thread)
        seen.update(enabled=runner.news_enabled, universe=runner.universe())
        return "stopped"

    monkeypatch.setattr(ar, "run_alloc_session", fake_session)
    assert asyncio.run(main.run_session(asyncio.Event())) == "stopped"
    assert seen["created"] == (False, NewsLimits(tilt_max_pct=3.0), [A, B])  # 끔: 위성은 대상 밖
    assert seen["limits"] == NewsLimits(tilt_max_pct=3.0) and polls == [False]
    assert seen["view"].status == "disabled" and seen["later"].status == "none"  # 테스트 경로엔 스탠스 파일 없음
    assert seen["requested"] == (False, True, 0)
    assert seen["enabled"] is True and seen["universe"][:2] == [A, B] and DEF in seen["universe"]


def test_alloc_session_runner_follows_stop_event(monkeypatch):
    """세션이 실행기에 stop_event.is_set 을 넣는다 - 15:10 재조정(워커 스레드) 중 '정지'가 남은 매수·재주문을 멈추게."""
    fake = FakeBroker({}, 1, {A: 1, B: 1})
    _setup(monkeypatch, fake, Market("10:00:00", "10:00:10", 2), [])
    seen: dict = {}

    async def fake_session(runner, stop_event, kill_event, *, market_open, now, refresh, on_tick, tick_sec):
        seen["before"] = runner.stop_requested()
        stop_event.set()
        seen["after"] = runner.stop_requested()
        return "stopped"

    monkeypatch.setattr(ar, "run_alloc_session", fake_session)
    assert asyncio.run(main.run_session(asyncio.Event())) == "stopped"
    assert seen == {"before": False, "after": True}


def test_alloc_session_runs_pause_watch_beside_its_loop(monkeypatch):
    """PC 대기 감지는 계좌 조회를 기다리는 자산배분 루프(on_tick)가 아니라 따로 도는 멈춤 감시가 한다 - 세션 동안만."""
    fake = FakeBroker({}, 1, {A: 1, B: 1})
    _setup(monkeypatch, fake, Market("10:00:00", "10:00:10", 2), [])
    seen: dict = {}

    async def fake_session(runner, stop_event, kill_event, *, market_open, now, refresh, on_tick, tick_sec):
        seen["during"] = [t for t in asyncio.all_tasks() if t.get_name() == session_watch.PAUSE_WATCH_TASK]
        return "stopped"

    async def run():
        reason = await main.run_session(asyncio.Event())
        await asyncio.sleep(0.01)
        return reason

    monkeypatch.setattr(ar, "run_alloc_session", fake_session)
    assert asyncio.run(run()) == "stopped"
    assert len(seen["during"]) == 1 and seen["during"][0].cancelled()


def test_write_daily_report_appends_alloc_section(monkeypatch, tmp_path):
    log_dir = resolve_log_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / f"alloc-{date.today().isoformat()}.jsonl").write_text(
        json.dumps({"kind": "result", "status": "none", "budget": 1, "equity": 1, "held": {}, "target": {}}) + "\n",
        encoding="utf-8")
    main.write_daily_report()
    report = log_dir / "reports" / f"report-{date.today().isoformat()}.md"
    assert report.read_text(encoding="utf-8").count("## 자산배분") == 1  # write_report 가 붙인다 - 두 번 붙이지 않게
