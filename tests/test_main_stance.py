"""main 의 시장 스탠스 연결 (설계 2026-10-29 §4) - 기준 종목 값 주입(실제·가상 엔진), 대시보드 상태, 1회 주문 상한,
등급 바뀜 이벤트, 워밍업 전일 종가·재시도, 설정. KIS 는 가짜."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

import main
from strategy_builder.core import data_fetcher
from strategy_builder.core.signal import Action
from strategy_builder.runtime import BOT_STATE, BotSettings
from strategy_builder.runtime.presets import PRESET_FIELDS
from strategy_builder.strategies import ScalpParams, market_stance
from strategy_builder.strategies.market_stance import MarketStance
from tests.test_scalper import FLAT, P, Exec, run_ticks, scalp_env  # noqa: F401 (fixture)

DAY = "20260929"  # test_scalper.T0 (10:00) 의 날짜
CRASH, STRONG = MarketStance(0, -3.0), MarketStance(3, 3.0)


def _client(code: str, name: str, ex: Exec) -> "main.SignalClient":
    """초단타 클라이언트 (실행기는 test_scalper 의 가짜, 검토기 없음)."""
    return main.SignalClient(code, name, ex, main.KillSwitch(ex), None)


@pytest.fixture
def market(scalp_env, monkeypatch):  # noqa: F811
    """기준 종목(069500)·일반(229200)·인버스(114800) 클라이언트가 활성인 세션, 시장 스탠스 켬, 주문 상한·짝 없음."""
    monkeypatch.setattr(main, "SCALP_PARAMS", replace(P, stance=True))
    monkeypatch.setattr(main, "REGIME_REF", "069500")
    monkeypatch.setattr(main, "MAX_ORDER_AMOUNT", 0)
    monkeypatch.setattr(main, "PAIRS", {})
    ex = Exec()
    clients = {c.stock_code: c for c in (_client("069500", "KODEX 200", ex), _client("229200", "KODEX 코스닥150", ex),
                                         _client("114800", "KODEX 인버스", ex))}
    monkeypatch.setattr(main, "_active_clients", clients)
    return clients, ex, scalp_env


def test_market_stance_source_rules(market, monkeypatch):
    """기준 종목 엔진의 값을 기준 종목 자신 포함 모든 종목이 받는다. 인버스·기준 없음·기준이 초단타 아님은 None(중립)."""
    clients, _, _ = market
    ref, other, inverse = clients["069500"], clients["229200"], clients["114800"]
    ref.scalper.stance = CRASH
    assert ref._market_stance() is CRASH and other._market_stance() is CRASH
    assert inverse._market_stance() is None
    monkeypatch.setattr(main, "REGIME_REF", "")
    assert other._market_stance() is None
    monkeypatch.setattr(main, "REGIME_REF", "069500")
    monkeypatch.setattr(main, "_active_clients", {"229200": other})  # 기준 종목이 관심종목에 없음
    assert other._market_stance() is None
    monkeypatch.setattr(main, "_active_clients", clients)
    ref.scalper = None
    assert other._market_stance() is None


def test_ref_entry_uses_grade_of_this_tick(market, monkeypatch):
    """기준 종목 자신은 그 틱에 계산한 등급으로 진입을 정한다: 다시 받은 전일 종가가 돌파 틱에 들어가 그 틱에 처음 급락이
    돼도 사지 않는다(예전엔 틱 앞에서 넣은 한 틱 앞의 값 = 없음으로 샀다). 가상 엔진도 같은 틱의 값을 받는다 (2026-10-30 리뷰)."""
    clients, ex, clock = market
    monkeypatch.setattr(main, "SHADOW_ENABLED", True)
    ref = clients["069500"]
    run_ticks(ref, clock, FLAT)
    assert ref.scalper.stance is None
    ref._pending_anchor = 103_000.0  # 세션 루프가 다시 받아 둔 전일 종가 → 다음 틱(100,100 = −2.82%)에 넣는다
    run_ticks(ref, clock, [100_100])
    assert ex.calls == [] and ref.scalper.last_block == "시장 스탠스 급락 (전일 대비 -2.82%)"
    assert ref.scalper.market_stance == ref.scalper.stance and ref.scalper.stance.grade == "급락"
    assert {e.market_stance for e in ref.shadow.engines.values()} == {ref.scalper.stance}
    row = next(s for s in BOT_STATE.snapshot()["stocks"] if s["code"] == "069500")
    assert row["stance"]["grade"] == "급락"


def test_only_current_ref_uses_its_own_grade(market, monkeypatch):
    """기준 종목을 바꾸면 예전 기준 종목은 새 기준 종목 값을 주입받는다. 인버스가 기준이어도 자기 등급을 쓰지 않는다(중립)."""
    clients, _, clock = market
    old, new = clients["069500"], clients["229200"]
    run_ticks(old, clock, [100_000])
    assert old.scalper.self_stance is True
    monkeypatch.setattr(main, "REGIME_REF", "229200")
    new.scalper.stance = CRASH
    run_ticks(old, clock, [100_000])
    assert old.scalper.self_stance is False and old.scalper.market_stance is CRASH
    monkeypatch.setattr(main, "REGIME_REF", "114800")
    inverse = clients["114800"]
    inverse.scalper.set_prev_close(1_100, DAY)
    run_ticks(inverse, clock, [1_000])
    assert inverse.scalper.self_stance is False and inverse.scalper.market_stance is None


def test_crash_blocks_in_engine_before_account_checks(market, monkeypatch):
    """급락이면 엔진이 막아 매수 확인(잔고·검토기 KIS 호출)까지 가지 않는다. 가상 엔진에도 같은 값, 대시보드에 적용 등급."""
    clients, ex, clock = market
    monkeypatch.setattr(main, "SHADOW_ENABLED", True)
    ref, other = clients["069500"], clients["229200"]
    ref.scalper.stance = CRASH
    checks: list = []
    monkeypatch.setattr(other, "_scalp_buy_block", lambda *a: checks.append(a) or (None, "x", 1))
    run_ticks(other, clock, FLAT + [100_100])
    assert ex.calls == [] and checks == []
    assert other.scalper.last_block == "시장 스탠스 급락 (전일 대비 -3.00%)"
    assert {e.market_stance for e in other.shadow.engines.values()} == {CRASH}
    row = next(s for s in BOT_STATE.snapshot()["stocks"] if s["code"] == "229200")
    assert row["stance"] == {"grade": "급락", "mult": 0.0, "day_pct": -3.0}
    run_ticks(clients["114800"], clock, [1_000] * 3)  # 인버스는 적용 등급 없음
    assert next(s for s in BOT_STATE.snapshot()["stocks"] if s["code"] == "114800")["stance"] is None


def test_upsizing_multiplier_still_clipped_by_order_cap(market, monkeypatch):
    """키우는 배율(지금은 없음 - 1.2 로 바꿔 시험)로 엔진이 11주를 내도 1회 주문 상한이 그대로 자른다
    (상한 100만원 @ 매도1 100,105원 → 9주). 실전 안전장치는 배율과 무관하다."""
    clients, ex, clock = market
    monkeypatch.setattr(market_stance, "MULTS", (0.0, 0.75, 1.0, 1.2))
    clients["069500"].scalper.stance = STRONG
    other = clients["229200"]
    run_ticks(other, clock, FLAT + [100_100])
    assert [(a, q) for a, q, _, _ in ex.calls] == [(Action.BUY, 11)]
    monkeypatch.setattr(main, "MAX_ORDER_AMOUNT", 1_000_000)
    c = _client("305720", "KODEX 2차전지산업", ex)
    run_ticks(c, clock, FLAT + [100_100])
    assert [(a, q) for a, q, _, _ in ex.calls][-1] == (Action.BUY, 9)


def test_flag_off_no_effect_and_no_state(market, monkeypatch):
    """설정이 꺼져 있으면 급락이어도 산다 (엔진 계산만), 대시보드 적용 등급도 없음."""
    clients, ex, clock = market
    monkeypatch.setattr(main, "SCALP_PARAMS", P)
    clients["069500"].scalper.stance = CRASH
    run_ticks(clients["229200"], clock, FLAT + [100_100])
    assert [(a, q) for a, q, _, _ in ex.calls] == [(Action.BUY, 9)]
    assert next(s for s in BOT_STATE.snapshot()["stocks"] if s["code"] == "229200")["stance"] is None


def _stance_events(monkeypatch) -> list:
    """BOT_STATE.add_event 를 가로채 '시장 스탠스' system 이벤트의 (문구, 외부 알림 여부) 를 모은다."""
    seen: list = []
    real = BOT_STATE.add_event

    def add(kind: str, message: str, notify: bool = False, **data) -> None:
        if kind == "system" and message.startswith("시장 스탠스"):
            seen.append((message, notify))
        real(kind, message, notify, **data)

    monkeypatch.setattr(BOT_STATE, "add_event", add)
    return seen


def test_grade_change_events_from_ref_only(market, monkeypatch):
    """기준 종목 틱에서 등급이 바뀔 때만 이벤트 (처음 등급 포함), 급락에 들어가고 풀릴 때만 외부 알림. 다른 종목은 내지 않는다."""
    clients, _, clock = market
    seen = _stance_events(monkeypatch)
    ref = clients["069500"]
    ref.scalper.set_prev_close(100_000, DAY)
    run_ticks(ref, clock, [100_000, 98_900, 97_400, 97_500, 98_800, 99_600])
    assert seen == [
        ("시장 스탠스 보합 (KODEX 200 전일 대비 +0.00%) - 초단타 1회 매수 ×1", False),
        ("시장 스탠스 보합→약세 (KODEX 200 전일 대비 -1.10%) - 초단타 1회 매수 ×0.75", False),
        ("시장 스탠스 약세→급락 (KODEX 200 전일 대비 -2.60%) - 초단타 신규·추가 매수 중지", True),
        ("시장 스탠스 급락→약세 (KODEX 200 전일 대비 -1.20%) - 초단타 1회 매수 ×0.75", True),
        ("시장 스탠스 약세→보합 (KODEX 200 전일 대비 -0.40%) - 초단타 1회 매수 ×1", False),
    ]
    run_ticks(clients["229200"], clock, [100_000] * 3)
    assert len(seen) == 5


def test_grade_change_events_silent_when_off(market, monkeypatch):
    """설정이 꺼져 있으면 등급이 바뀌어도 이벤트를 내지 않는다 (켜는 순간 지금 등급부터 알린다)."""
    clients, _, clock = market
    monkeypatch.setattr(main, "SCALP_PARAMS", P)
    seen = _stance_events(monkeypatch)
    ref = clients["069500"]
    ref.scalper.set_prev_close(100_000, DAY)
    run_ticks(ref, clock, [100_000, 97_400])
    assert seen == []
    monkeypatch.setattr(main, "SCALP_PARAMS", replace(P, stance=True))
    run_ticks(ref, clock, [97_300, 97_200])
    assert seen == [("시장 스탠스 급락 (KODEX 200 전일 대비 -2.70%) - 초단타 신규·추가 매수 중지", True)]


def test_grade_events_reset_when_stance_disappears(market, monkeypatch):
    """등급이 없어지면(날짜 바뀜·전일 종가 없음) 조용히 지우고, 다시 생기면 화살표 없이 지금 등급부터 알린다."""
    clients, _, _ = market
    seen = _stance_events(monkeypatch)
    ref = clients["069500"]
    weak = MarketStance(1, -1.2)
    ref._note_stance(weak)
    ref._note_stance(None)
    assert ref._stance_seen is None and len(seen) == 1
    ref._note_stance(weak)
    assert seen == [("시장 스탠스 약세 (KODEX 200 전일 대비 -1.20%) - 초단타 1회 매수 ×0.75", False)] * 2


class _Ex:
    env_dv = "demo"


def test_warm_up_fetches_prev_close_for_ref(monkeypatch):
    """기준 종목은 스탠스(실제 또는 가상 변형)가 켜져 있으면 국면이 꺼져 있어도 일봉 한 번으로 시가·전일 종가를 받는다.
    기준이 아니고 국면·섀도가 꺼져 있으면 묻지 않는다."""
    anchors: list = []
    monkeypatch.setattr(data_fetcher, "get_intraday_minutes", lambda c, e, pages=1: [])
    monkeypatch.setattr(data_fetcher, "get_day_anchor", lambda c, e: anchors.append(c) or (14_100.0, 13_900.0))
    monkeypatch.setattr(main, "STRATEGY", "scalp")
    monkeypatch.setattr(main, "REGIME_REF", "069500")
    monkeypatch.setattr(main, "SHADOW_ENABLED", False)
    monkeypatch.setattr(main, "SCALP_PARAMS", ScalpParams(trend_sec=0, slow_sec=60, stance=True))
    ref = main.SignalClient("069500", "K", _Ex(), None)
    main.warm_up_scalper(ref)
    assert anchors == ["069500"] and ref.scalper.prev_close == 13_900.0 and ref.scalper._day_open == 14_100.0
    main.warm_up_scalper(main.SignalClient("229200", "K", _Ex(), None))
    assert anchors == ["069500"]
    monkeypatch.setattr(main, "SCALP_PARAMS", ScalpParams(trend_sec=0, slow_sec=60))  # 실제 끔, 섀도 '스탠스 켬' 변형
    monkeypatch.setattr(main, "SHADOW_ENABLED", True)
    ref = main.SignalClient("069500", "K", _Ex(), None)
    main.warm_up_scalper(ref)
    assert anchors == ["069500"] * 2 and ref.scalper.prev_close == 13_900.0
    assert {e.prev_close for e in ref.shadow.engines.values()} == {13_900.0}


def test_ref_prev_close_retried_until_received(market, monkeypatch):
    """기준 종목 전일 종가를 못 받았으면 60초마다 다시 묻고, 받은 값은 기준 종목 틱이 엔진·가상 엔진에 넣는다."""
    clients, _, clock = market
    ref = clients["069500"]
    answers = [(None, None), (None, 99_000.0)]
    calls: list = []
    monkeypatch.setattr(data_fetcher, "get_day_anchor", lambda c, e: calls.append(c) or answers.pop(0))
    asyncio.run(main._retry_stance_anchor(1_000.0))
    asyncio.run(main._retry_stance_anchor(1_030.0))  # 60초 전 - 묻지 않음
    assert calls == ["069500"] and ref._pending_anchor is None
    asyncio.run(main._retry_stance_anchor(1_061.0))
    assert ref._pending_anchor == 99_000.0
    asyncio.run(main._retry_stance_anchor(1_200.0))  # 받아 둔 값이 반영되기 전에는 다시 묻지 않음
    run_ticks(ref, clock, [97_000])
    assert ref._pending_anchor is None and ref.scalper.prev_close == 99_000.0
    assert ref.scalper.stance == MarketStance(1, -2.020202)
    assert {e.prev_close for e in ref.shadow.engines.values()} == {99_000.0}
    asyncio.run(main._retry_stance_anchor(1_300.0))  # 이미 있으면 묻지 않음
    assert calls == ["069500", "069500"]


def test_pending_prev_close_applies_without_shadow(market):
    """가상 매매가 없는 클라이언트도 다시 받은 전일 종가를 기준 종목 틱이 엔진에 넣는다."""
    clients, _, clock = market
    ref = clients["069500"]
    ref.shadow = None
    ref._pending_anchor = 99_000.0
    run_ticks(ref, clock, [97_000])
    assert ref._pending_anchor is None and ref.scalper.prev_close == 99_000.0
    assert ref.scalper.stance == MarketStance(1, -2.020202)


def test_offered_prev_close_waits_until_taken(market):
    """세션 루프가 넣어 둔 전일 종가는 기준 종목 틱이 꺼낼 때까지 그대로다 (두 번째 값으로 덮지 않고, 꺼내면 비어 있다)."""
    clients, _, _ = market
    ref = clients["069500"]
    ref.offer_anchor(99_000.0)
    ref.offer_anchor(98_000.0)
    assert ref.anchor_pending and ref._take_anchor() == 99_000.0
    assert not ref.anchor_pending and ref._take_anchor() is None


def test_retry_skips_when_not_needed(market, monkeypatch):
    """기준 종목이 없거나, 실제·가상 모두 스탠스를 쓰지 않으면 묻지 않는다."""
    clients, _, _ = market
    monkeypatch.setattr(data_fetcher, "get_day_anchor", lambda c, e: pytest.fail("묻지 않아야 함"))
    monkeypatch.setattr(main, "SCALP_PARAMS", P)
    monkeypatch.setattr(main, "SHADOW_ENABLED", False)
    asyncio.run(main._retry_stance_anchor(1_000.0))
    monkeypatch.setattr(main, "_active_clients", {"229200": clients["229200"]})
    monkeypatch.setattr(main, "SCALP_PARAMS", replace(P, stance=True))
    asyncio.run(main._retry_stance_anchor(1_000.0))


class _ChangingDict(dict):
    """다른 스레드가 고치는 중인 dict 흉내 - 돌기 시작하면 RuntimeError (dictionary changed size during iteration)."""

    def _boom(self, *a, **kw):
        raise RuntimeError("dictionary changed size during iteration")

    values = items = keys = __iter__ = _boom


def test_stance_needed_does_not_walk_shadow_engines(market, monkeypatch):
    """세션 루프(이벤트 루프 스레드)는 기준 종목의 가상 엔진 dict 를 돌지 않는다 - 그 종목 틱 스레드의 `set_params` 가 같은
    dict 를 바꾸는 중이면 RuntimeError 로 세션이 끝났다 (2026-10-30 리뷰). 섀도는 늘 스탠스 켬/끔 변형 하나를 돌린다."""
    clients, _, _ = market
    ref = clients["069500"]
    monkeypatch.setattr(main, "SCALP_PARAMS", P)  # 실제 끔 - 섀도 '스탠스 켬' 변형 때문에 필요
    monkeypatch.setattr(main, "SHADOW_ENABLED", True)
    ref.shadow.engines = _ChangingDict(ref.shadow.engines)
    assert main._stance_needed(ref) is True
    calls: list = []
    monkeypatch.setattr(data_fetcher, "get_day_anchor", lambda c, e: calls.append(c) or (None, 99_000.0))
    asyncio.run(main._retry_stance_anchor(1_000.0))
    assert calls == ["069500"] and ref._pending_anchor == 99_000.0
    monkeypatch.setattr(main, "SHADOW_ENABLED", False)
    assert main._stance_needed(ref) is False


@pytest.mark.parametrize("on", [False, True])
def test_shadow_variants_always_run_stance_on(on):
    """`_stance_needed` 의 전제: 섀도 변형에는 시장 스탠스를 켠 엔진이 늘 있다 (켜져 있으면 현재 설정, 꺼져 있으면 '켬' 변형)."""
    from strategy_builder.runtime.presets import shadow_variants
    assert any(p.stance for p in shadow_variants(replace(P, stance=on)).values())


def test_retry_failure_is_neutral_not_session_end(market, monkeypatch, caplog):
    """전일 종가 재조회가 예외를 내도 세션 루프로 올리지 않는다 (실패 = 중립). 같은 오류는 한 번만 스택을 남긴다."""
    clients, _, _ = market

    def boom(code: str, env: str) -> tuple:
        raise ValueError("깨진 응답")

    monkeypatch.setattr(data_fetcher, "get_day_anchor", boom)
    asyncio.run(main._retry_stance_anchor(1_000.0))
    asyncio.run(main._retry_stance_anchor(1_100.0))
    assert clients["069500"]._pending_anchor is None
    assert sum("전일 종가 재조회 실패" in r.getMessage() for r in caplog.records) == 1


def test_retry_fetches_the_ref_it_looked_up(market, monkeypatch):
    """재조회는 찾은 기준 종목 클라이언트의 코드로 묻는다 - 그사이 설정이 기준 종목을 바꿔도 다른 종목의 전일 종가를
    예전 기준 종목에 넣지 않는다."""
    clients, _, _ = market
    real_needed = main._stance_needed

    def needed_then_switch(client: "main.SignalClient") -> bool:
        """판단 직후 대시보드가 기준 종목을 바꾼 상황."""
        out = real_needed(client)
        monkeypatch.setattr(main, "REGIME_REF", "229200")
        return out

    monkeypatch.setattr(main, "_stance_needed", needed_then_switch)
    calls: list = []
    monkeypatch.setattr(data_fetcher, "get_day_anchor", lambda c, e: calls.append(c) or (None, 99_000.0))
    asyncio.run(main._retry_stance_anchor(1_000.0))
    assert calls == ["069500"] and clients["069500"]._pending_anchor == 99_000.0


def test_settings_field_maps_to_engine_outside_presets(monkeypatch):
    """설정 scalp_stance 는 엔진 stance 로 가고(문자열 true/false 도), 프리셋 전환이 바꾸지 않는다(PRESET_FIELDS 밖).
    기본은 끔 - 사전 등록 평가에서 최근 실전 틱(S1) 조건을 못 넘었다 (research-log §2-18)."""
    assert BotSettings().scalp_stance is False and BotSettings().scalp_params().stance is False
    assert "scalp_stance" not in PRESET_FIELDS
    assert BotSettings.from_dict({"scalp_stance": True}).scalp_params().stance is True
    assert BotSettings.from_dict({"scalp_stance": "false"}).scalp_params().stance is False
    BotSettings.from_dict({"scalp_stance": True}).apply(main)
    assert main.SCALP_PARAMS.stance is True
