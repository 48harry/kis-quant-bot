"""main 의 뉴스 스탠스 연결 - `_poll_news`(60초에 한 번 확인, 예외는 중립)·초단타는 뉴스 스탠스를 쓰지 않음
(2026-10-29 - 초단타는 시장 스탠스, 뉴스는 자산배분 전용)·세션 루프의 확인 시점. 파일·네트워크는 가짜."""

from __future__ import annotations

import asyncio
import logging
import time

import pytest

import main
from strategy_builder.core.signal import Action
from strategy_builder.core.websocket_manager import OrderbookWebSocketManager
from strategy_builder.runtime import BOT_STATE, news_stance
from strategy_builder.runtime.news_stance import StanceView
from strategy_builder.strategies.scalper import ScalpDecision
from tests.test_integration_session import _run_session, session  # noqa: F401 (fixture)
from tests.test_scalper import FLAT, Exec, run_ticks, scalp_env  # noqa: F401 (fixture)


def _fake_poll(monkeypatch, view: StanceView) -> list:
    """NEWS.poll 을 가짜로 - 받은 enabled 값을 모으고 view 를 돌려준다."""
    calls: list = []

    def poll(enabled: bool) -> StanceView:
        calls.append(enabled)
        return view

    monkeypatch.setattr(news_stance.NEWS, "poll", poll)
    return calls


def test_initial_view_is_none():
    """세션이 확인하기 전 보기는 중립(none) - conftest 가 테스트마다 되돌린다."""
    assert main._news_view == StanceView("none") and not main._news_view.active
    assert main.NEWS_POLL_SEC == 60


def test_poll_throttled_60s(monkeypatch):
    """60초 안에 다시 부르면 파일을 다시 보지 않고 직전 보기를 돌려준다 - force 면 바로, 60초가 지나면 다시."""
    view = StanceView("active")
    calls = _fake_poll(monkeypatch, view)
    monkeypatch.setattr(main, "_news_next_poll", None)
    assert main._poll_news() is view and main._poll_news() is view
    assert calls == [True] and main._news_view is view
    main._poll_news(force=True)
    assert len(calls) == 2
    monkeypatch.setattr(main, "_news_next_poll", time.monotonic() - 1)  # 60초 지남
    main._poll_news()
    assert len(calls) == 3
    monkeypatch.setattr(main, "NEWS_ENABLED", False)  # 부를 때의 설정을 넘긴다
    main._poll_news(force=True)
    assert calls[-1] is False


def test_poll_exception_neutral(monkeypatch, caplog):
    """확인 중 예외 → 로그 + invalid(중립) 보기 (세션 루프를 깨지 않는다)."""
    def boom(enabled: bool) -> StanceView:
        raise RuntimeError("디스크 고장")

    monkeypatch.setattr(news_stance.NEWS, "poll", boom)
    with caplog.at_level(logging.ERROR):
        view = main._poll_news(force=True)
    assert view.status == "invalid" and view.reason == "디스크 고장" and main._news_view is view
    assert not view.active and "뉴스 스탠스 확인 실패" in caplog.text


# ---------------------------------------------------------------------------
# 초단타는 뉴스 스탠스를 쓰지 않는다 (2026-10-29 - 아침 뉴스가 하루 종일 고정돼 10/27 갭 상승·10/28 코스피 +6% 날에도
# 매수를 막고 줄였다. 초단타 스탠스는 그날 시세로 엔진이 정하고(시장 스탠스), 뉴스는 자산배분 15:10 전용)
# ---------------------------------------------------------------------------

# 예전 규칙(초단타 요인 세기 → D = -7)이면 일반 종목 신규·추가 매수를 막고 인버스는 1.2배로 키우던 강한 비관 스탠스
DOWN7 = {"geopolitics": 2.5, "oil": 2.0}


def _bearish_news(monkeypatch) -> None:
    """세션 루프가 확인해 둔 것처럼 강한 비관 뉴스 스탠스를 적용 중(active)으로 둔다."""
    monkeypatch.setattr(main, "_news_view", StanceView("active", alloc=dict(DOWN7)))


def _scalp_client(name: str = "KODEX 200", code: str = "069500") -> "main.SignalClient":
    """초단타 클라이언트 (실행기·잔고는 test_scalper 의 가짜, 검토기 없음)."""
    ex = Exec()
    return main.SignalClient(code, name, ex, main.KillSwitch(ex), None)


@pytest.fixture
def buy_env(scalp_env, monkeypatch):  # noqa: F811
    """`_scalp_buy_block` 이 끝까지 통과하는 환경: 주문 상한·하루 손실 한도 없음, 짝 없음, 비중·매수 가능 넉넉."""
    monkeypatch.setattr(main, "MAX_ORDER_AMOUNT", 0)
    monkeypatch.setattr(main, "DAILY_LOSS_LIMIT", 0)
    monkeypatch.setattr(main, "_loss_limit_day", None)
    monkeypatch.setattr(main, "PAIRS", {})
    monkeypatch.setattr(main, "_active_clients", {})
    return scalp_env


def test_news_stance_does_not_change_scalp_buy(buy_env, monkeypatch):
    """강한 비관 뉴스 스탠스가 적용 중이어도 초단타 매수 확인은 결정을 그대로 통과시킨다 (일반·인버스 모두 - 수량·막힘 불변)."""
    _bearish_news(monkeypatch)
    for name, code in (("KODEX 200", "069500"), ("KODEX 인버스", "114800")):
        decision = ScalpDecision("BUY", 10, 100_000, "r")
        out, why, wait = _scalp_client(name, code)._scalp_buy_block(decision, 100_000, {}, 100_005)
        assert out is decision and (why, wait) == ("", 0)


def test_order_ignores_news_stance(scalp_env, monkeypatch):  # noqa: F811
    """엔진 돌파 매수(9주)가 비관 뉴스 스탠스에도 그대로 9주 주문되고, 뉴스 사유의 '매수 신호 보류' 기록이 없다."""
    _bearish_news(monkeypatch)
    ex = Exec()
    c = main.SignalClient("069500", "KODEX 200", ex, main.KillSwitch(ex), None)
    run_ticks(c, scalp_env, FLAT + [100_100])
    assert [(a, q) for a, q, _, _ in ex.calls] == [(Action.BUY, 9)] and c.scalper.position.qty == 9
    notes = [e["message"] for e in BOT_STATE.snapshot()["events"] if e["kind"] == "signal"]
    assert not [m for m in notes if "뉴스 스탠스" in m]


# ---- 세션 루프의 확인 시점 -------------------------------------------------------------------------------


def _record_session_calls(monkeypatch) -> list:
    """세션이 뉴스 확인·잔고 대조·구독을 부른 순서를 모은다 (확인은 가짜로 바꿔 파일을 보지 않는다)."""
    order: list = []
    monkeypatch.setattr(main, "_poll_news", lambda force=False: order.append(("poll", force)))
    orig_sync = main._sync_holdings_at_start
    monkeypatch.setattr(main, "_sync_holdings_at_start", lambda clients: order.append("sync") or orig_sync(clients))
    orig_sub = OrderbookWebSocketManager.subscribe_orderbook

    async def subscribe(self, stock_code, client) -> None:
        order.append(("subscribe", stock_code))
        await orig_sub(self, stock_code, client)

    monkeypatch.setattr(OrderbookWebSocketManager, "subscribe_orderbook", subscribe)
    return order


@pytest.mark.parametrize("strategy, ticks", [("scalp", 30), ("swing_rsi", 10)])
def test_session_does_not_poll_news(session, monkeypatch, strategy, ticks):  # noqa: F811
    """초단타·스윙 세션은 뉴스 스탠스를 쓰지 않으므로 확인도(그 이벤트도) 하지 않는다 - 확인은 자산배분 세션만."""
    order = _record_session_calls(monkeypatch)
    session({"069500": [100_000] * ticks})
    monkeypatch.setattr(main, "STRATEGY", strategy)
    assert asyncio.run(_run_session()) == "market_closed"
    assert ("subscribe", "069500") in order and not [o for o in order if o[0] == "poll"]
