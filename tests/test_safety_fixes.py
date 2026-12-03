"""
전체 점검(2026-09-29)에서 찾은 결함의 회귀 테스트.

주문 안전: 잔고 조회 실패로 포지션을 잃지 않음, 주문 처리 예외 후 멈추지 않음, 킬 스위치 뒤 매수 차단,
응답 없는 주문의 체결 확인, 매도 실패 재시도 간격, 짝 종목 계좌 보유 확인.
KIS 계층: 주문 재시도 범위, 토큰 만료 재발급, 오류 본문 코드, 잔고 캐시 세대.
설정·대시보드: 숫자 형식, 최대치, 외부 Host·출처 차단, 로그 번호 재시작.
"""

from dataclasses import replace

import pandas as pd
import pytest

import main
from strategy_builder.core import data_fetcher
from strategy_builder.core.order_executor import OrderExecutor
from strategy_builder.core.signal import Action, Signal
from strategy_builder.runtime import BOT_STATE, BotSettings, SettingsError
from strategy_builder.runtime import settings as settings_mod
from strategy_builder.strategies import ScalpEngine
from tests.conftest import FakeResp, HttpResp, dashboard_client
from tests.test_scalper import FLAT, T0, P, feed, run_ticks, scalp_env  # noqa: F401 (fixture)

# ---------------------------------------------------------------------------
# 초단타 주문 경로
# ---------------------------------------------------------------------------


class PM:
    """잔고 조회 가짜: fresh 는 값 하나 또는 순서대로 돌려줄 목록 (목록의 마지막 값은 그 뒤로 계속 돌려준다)"""

    def __init__(self, fresh=0, partner_qty=0):
        self.fresh, self.partner_qty, self.calls = fresh, partner_qty, 0

    def get_positions(self, refresh=False):
        return None

    def get_holding_quantity(self, code):
        return self.partner_qty

    def get_position(self, code):
        return {"eval_amount": 0}

    def fresh_holding_quantity(self, code):
        self.calls += 1
        if isinstance(self.fresh, list):
            return self.fresh.pop(0) if len(self.fresh) > 1 else self.fresh[0]
        return self.fresh


class Exec:
    """실행기 가짜. 실패는 기본적으로 응답 없음(결과 불명 - 실제 _execute_order 의 타임아웃처럼 attrs 없음 = 불명으로 취급),
    rejected=True 면 확정 거부(uncertain=False)."""

    env_dv = "demo"

    def __init__(self, pm, fail_buy=0, fail_sell=0, rejected=False):
        self.position_manager, self.fail_buy, self.fail_sell = pm, fail_buy, fail_sell
        self.rejected = rejected
        self.calls = []
        self.halt_buys = False

    def _failed(self):
        res = pd.DataFrame()
        if self.rejected:
            res.attrs.update(error_code="APBK0000", error_msg="거부", uncertain=False)
        return res

    def execute_signal(self, signal, verify_holding=True):
        self.calls.append(signal.action)
        if signal.action == Action.BUY and self.fail_buy:
            self.fail_buy -= 1
            return self._failed()
        if signal.action == Action.SELL and self.fail_sell:
            self.fail_sell -= 1
            return self._failed()
        return pd.DataFrame([{"ODNO": "1"}])


@pytest.fixture
def clock(scalp_env, monkeypatch):  # noqa: F811
    """time.time 과 time.monotonic 을 같은 가짜 시계로 (대조 주기·재시도 대기 확인용)"""
    monkeypatch.setattr(main.time, "monotonic", lambda: scalp_env["t"])
    monkeypatch.setattr(main, "PAIRS", {})
    monkeypatch.setattr(main, "_active_clients", {})
    return scalp_env


def _client(ex):
    return main.SignalClient("069500", "KODEX 200", ex, main.KillSwitch(ex), None)


def test_failed_balance_query_does_not_drop_position(clock):
    pm = PM(fresh=0)
    c = _client(Exec(pm))
    run_ticks(c, clock, FLAT + [100_100])  # 돌파 매수 9주
    assert c.scalper.position and c.scalper.position.qty == 9
    pm.fresh = None  # 잔고 조회 실패
    run_ticks(c, clock, [100_100] * 40)
    assert c.scalper.position is not None
    pm.fresh = 0  # 잔고 0 이 한 번 나와도 바로 버리지 않는다 (체결 반영 지연 대비)
    run_ticks(c, clock, [100_100] * 30)
    assert c.scalper.position is not None
    run_ticks(c, clock, [100_100] * 30)  # 두 번 연속 → 조정
    assert c.scalper.position is None
    assert any("잔고 대조" in e["message"] for e in BOT_STATE.snapshot()["events"])


def test_no_reconcile_right_after_buy(clock):
    pm = PM(fresh=0)
    c = _client(Exec(pm))
    run_ticks(c, clock, FLAT + [100_100])
    calls = pm.calls
    run_ticks(c, clock, [100_100] * 20)  # 매수 후 30초 안에는 잔고 대조 안 함
    assert pm.calls == calls


def test_exception_before_order_releases_pending(clock, monkeypatch):
    c = _client(Exec(PM()))
    boom = {"n": 1}

    def buyable(code, price, env):
        if boom["n"]:
            boom["n"] -= 1
            raise RuntimeError("조회 오류")
        return {"quantity": 1000}

    monkeypatch.setattr(data_fetcher, "get_buyable_amount", buyable)
    run_ticks(c, clock, FLAT + [100_100])
    assert c.scalper.pending is None and c.scalper.last_block == "처리 오류 후 대기"
    run_ticks(c, clock, [100_000] * 12 + [100_200])  # 대기 후 다시 돌파 → 매수
    assert c.scalper.position is not None


def test_buy_blocked_after_kill_switch(clock):
    ex = Exec(PM())
    c = _client(ex)
    c.kill_switch.triggered = True  # 확인을 통과한 뒤 다른 종목에서 발동된 상황 (on_tick 첫 확인은 우회)
    c._on_tick_scalp(100_000, {})
    for px in FLAT[1:] + [100_100]:
        clock["t"] += 1
        c._on_tick_scalp(px, {"bid_prices": [px - 5], "ask_prices": [px + 5]})
    assert Action.BUY not in ex.calls and c.scalper.last_block == "킬 스위치 발동"


def test_executor_refuses_buy_when_halted(monkeypatch):
    ex = OrderExecutor("demo")
    sent = []
    monkeypatch.setattr(ex, "_execute_order", lambda **kw: sent.append(kw) or pd.DataFrame([{"ODNO": "1"}]))
    ex.halt_buys = True
    buy = Signal("069500", "K", Action.BUY, 0.9, "t", quantity=1)
    sell = Signal("069500", "K", Action.SELL, 1.0, "t", quantity=1)
    assert ex.execute_signal(buy).empty and not sent
    assert not ex.execute_signal(sell, verify_holding=False).empty  # 청산은 막지 않음


def test_kill_switch_sets_halt(monkeypatch):
    ex = Exec(PM())
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: {"total_eval": 1})
    monkeypatch.setattr(data_fetcher, "get_holdings_checked", lambda env: pd.DataFrame())
    main.KILL_SWITCH_EVENT.clear()
    assert main.KillSwitch(ex).trigger_manual() and ex.halt_buys
    main.KILL_SWITCH_EVENT.clear()


def test_timed_out_buy_confirmed_from_balance(clock):
    pm = PM(fresh=[0, 9])  # 주문 전 0주 → 응답은 실패였지만 잔고 9주
    ex = Exec(pm, fail_buy=1)
    c = _client(ex)
    run_ticks(c, clock, FLAT + [100_100] + [100_100] * 15)
    assert ex.calls.count(Action.BUY) == 1  # 다시 사지 않는다
    assert c.scalper.position and c.scalper.position.qty == 9
    assert any("잔고로 체결 확인" in e["message"] for e in BOT_STATE.snapshot()["events"])


def test_unverifiable_buy_waits(clock):
    pm = PM(fresh=[0, None])  # 실패 후 잔고 확인도 계속 실패
    ex = Exec(pm, fail_buy=1)
    c = _client(ex)
    run_ticks(c, clock, FLAT + [100_100] + [100_000] * 20 + [100_300])
    # 결과를 알 때까지 '주문 중'으로 묶여 다시 사지 않는다 (2026-10-18: 예전엔 60초 뒤 잊었다)
    assert ex.calls.count(Action.BUY) == 1 and c.scalper.position is None and c.scalper.pending == "BUY"
    row = next(s for s in BOT_STATE.snapshot()["stocks"] if s["code"] == "069500")
    assert row["waiting"].startswith("주문 결과 확인 중")


def test_failed_sell_retried_with_interval(clock):
    ex = Exec(PM(fresh=[100, 109]), fail_sell=10, rejected=True)  # 확정 거부 + 잔고 그대로 = 실제로 안 팔림
    c = _client(ex)
    run_ticks(c, clock, FLAT + [100_100] + [100_450] * 6)
    assert ex.calls.count(Action.SELL) == 3  # 2초 간격 (매 틱 재주문하지 않음)
    assert sum("초단타 매도 실패" in e["message"] for e in BOT_STATE.snapshot()["events"]) == 3
    assert c.scalper.position is not None


def test_timed_out_sell_confirmed_from_balance(clock):
    # 매수 전 100(사용자 보유) → 매수 9주 → 매도 응답 없음 → 잔고 100 = 마지막 확인 109 에서 9주 줄었음 → 체결
    ex = Exec(PM(fresh=100), fail_sell=1)
    c = _client(ex)
    run_ticks(c, clock, FLAT + [100_100, 100_450, 100_450])
    assert ex.calls.count(Action.SELL) == 1 and c.scalper.position is None
    assert c.scalper.trades and c.scalper.trades[-1].qty == 9


def test_pair_blocked_by_account_holding(clock, monkeypatch):
    monkeypatch.setattr(main, "PAIRS", {"069500": "114800", "114800": "069500"})
    ex = Exec(PM(partner_qty=5))  # 엔진은 모르지만 계좌에 인버스 보유
    c = _client(ex)
    run_ticks(c, clock, FLAT + [100_100])
    assert Action.BUY not in ex.calls and "계좌 보유 중" in c.scalper.last_block


def test_cap_uses_ask_price(clock, monkeypatch):
    monkeypatch.setattr(main, "MAX_ORDER_AMOUNT", 800_850)  # 현재가 100,100 이면 8주, 매도1 100,110 이면 7주
    ex = Exec(PM())
    c = _client(ex)
    run_ticks(c, clock, FLAT)
    c.on_tick(100_100, {"bid_prices": [100_090], "ask_prices": [100_110]})
    assert c.scalper.position and c.scalper.position.qty == 7


# ---------------------------------------------------------------------------
# 엔진
# ---------------------------------------------------------------------------

def test_trend_ema_tracks_even_when_filter_off():
    eng = ScalpEngine(replace(P, trend_sec=0))
    feed(eng, [10_000 + i for i in range(1800)])
    eng.params = replace(P, trend_sec=900)
    assert eng.indicators["ema_trend"] > 10_500  # 멈춘 첫 가격(10,000)이 아니라 따라온 값


def test_tick_size_uses_recent_spreads_only():
    eng = ScalpEngine(P)
    eng.on_tick(T0, 30_000, best_bid=29_999, best_ask=30_000)  # 이상 호가 한 번
    for i in range(1, 301):
        eng.on_tick(T0 + i, 30_000, best_bid=29_950, best_ask=30_000)
    assert eng.tick_size(30_000) == 50


# ---------------------------------------------------------------------------
# KIS 계층
# ---------------------------------------------------------------------------

def test_order_post_not_retried_on_ledger_limit(real_ka, monkeypatch):
    calls = []
    body = {"rt_cd": "1", "msg_cd": "EGW00215", "msg1": "초당 거래건수 초과"}
    monkeypatch.setattr(real_ka.requests, "post", lambda *a, **k: calls.append(1) or HttpResp(500, body))
    res = real_ka._url_fetch("/uapi/domestic-stock/v1/trading/order-cash", "TTTC0802U", "", {}, postFlag=True)
    assert not res.isOK() and len(calls) == 1
    assert res.getErrorCode() == "EGW00215" and "초당" in res.getErrorMessage()  # HTTP 오류 본문의 코드


def test_expired_token_reauthed_once(real_ka, monkeypatch):
    real_ka._autoReAuth = True
    seen = []
    responses = [HttpResp(500, {"rt_cd": "1", "msg_cd": "EGW00123", "msg1": "기간이 만료된 token"}),
                 HttpResp(200, {"rt_cd": "0", "msg_cd": "OK", "msg1": "ok", "output": {}})]

    def get(url, headers, params, timeout):
        seen.append(headers["authorization"])
        return responses.pop(0)

    def auth(svr="prod", product="01", url=None, force=False):
        assert force  # 만료 응답 뒤에는 저장된 토큰이 아니라 새 토큰
        real_ka._base_headers["authorization"] = "Bearer NEW"
        return True

    monkeypatch.setattr(real_ka, "_http_get", get)
    monkeypatch.setattr(real_ka, "auth", auth)
    real_ka._base_headers["authorization"] = "Bearer OLD"
    assert real_ka._url_fetch("/x", "TTTC8434R", "", {}).isOK()
    assert seen == ["Bearer OLD", "Bearer NEW"]


def test_reauth_failure_backs_off(real_ka, monkeypatch):
    tries = []
    monkeypatch.setattr(real_ka, "auth", lambda *a, **k: tries.append(1) and False)
    real_ka.reAuth(force=True)
    real_ka.reAuth(force=True)  # 실패 후 60초 안에는 다시 발급하지 않음
    assert len(tries) == 1


def test_auth_bad_server_returns_false(real_ka):
    assert real_ka.auth("nope") is False


def test_token_near_expiry_not_reused(real_ka):
    from datetime import datetime, timedelta
    exp = (datetime.now() + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
    real_ka.save_token("T", exp, "prod")
    assert real_ka.read_token("prod") is None
    exp = (datetime.now() + timedelta(hours=5)).strftime("%Y-%m-%d %H:%M:%S")
    real_ka.save_token("T2", exp, "prod")
    assert real_ka.read_token("prod") == "T2"


def test_holdings_checked_distinguishes_failure(monkeypatch):
    data_fetcher.clear_balance_cache()
    monkeypatch.setattr(data_fetcher, "_fetch_balance_raw", lambda env: None)
    assert data_fetcher.get_holdings_checked("demo") is None
    assert data_fetcher.get_holdings("demo").empty


def test_balance_fetched_before_order_is_not_cached(monkeypatch):
    data_fetcher.clear_balance_cache()
    calls = []

    def fetch(env):
        calls.append(1)
        if len(calls) == 1:
            data_fetcher.clear_balance_cache()  # 조회 중에 주문이 나가 캐시가 무효화됨
        return {"output1": [], "output2": [{"tot_evlu_amt": "1"}]}

    monkeypatch.setattr(data_fetcher, "_fetch_balance_raw", fetch)
    data_fetcher.get_deposit("demo")
    data_fetcher.get_deposit("demo")
    assert len(calls) == 2  # 첫 결과는 캐시되지 않음


def test_pending_orders_ask_for_unfilled(fake_ka):
    seen = {}

    def responder(api_url, tr_id, params):
        seen.update(params)
        return FakeResp(ok=True, output1=[])

    fake_ka._state["responder"] = responder
    data_fetcher.get_pending_orders("demo")
    assert seen["CCLD_DVSN"] == "02"


def test_to_int_overflow():
    assert data_fetcher._to_int("inf") == 0


# ---------------------------------------------------------------------------
# 설정 / 대시보드
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("field,value", [("scalp_cooldown_sec", True), ("scalp_cooldown_sec", 10.5),
                                         ("scalp_take_profit_pct", float("nan")), ("scalp_order_amount", "1e400"),
                                         ("scalp_order_amount", None)])
def test_settings_reject_bad_numbers(field, value):
    with pytest.raises(SettingsError):
        BotSettings.from_dict({field: value})


def test_demo_not_blocked_by_env_ceiling(monkeypatch):
    monkeypatch.setenv("MAX_ORDER_AMOUNT", "1000000")
    BotSettings.defaults_for("demo")  # 예전에는 모의 기본값(상한 0)이 최대치 검사에 걸려 대시보드가 안 떴다


def test_foreign_host_rejected(client):
    assert client.get("/api/status", headers={"Host": "evil.example"}).status_code == 403
    assert client.get("/api/status", headers={"Host": "127.0.0.1:8100"}).status_code == 200


def test_cross_origin_post_rejected(client):
    r = client.post("/api/bot/stop", headers={"Origin": "http://evil.example"})
    assert r.status_code == 403
    assert client.post("/api/bot/stop", headers={"Origin": "http://127.0.0.1:8100"}).status_code == 200
    assert client.post("/api/bot/stop").status_code == 200  # Origin 없는 요청(스크립트 등)은 허용


def test_logs_seq_resets_after_restart(client):
    import logging
    logging.getLogger("t").warning("재시작 후 로그")
    r = client.get("/api/logs?after=99999999").json()
    assert r["lines"] and r["last_seq"] < 99999999


def test_broken_settings_file_falls_back(tmp_path, monkeypatch):
    path = tmp_path / "bot_settings.json"
    path.write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(settings_mod, "DEFAULT_PATH", path)
    monkeypatch.setattr(main, "ENV_DV", "demo")
    monkeypatch.delenv("DASHBOARD_TOKEN", raising=False)
    BOT_STATE.reset()
    from dashboard.app import app
    with dashboard_client(app) as c:
        assert c.get("/api/status").status_code == 200
        assert any("설정 파일 오류" in e["message"] for e in c.get("/api/status").json()["bot"]["events"])
    BOT_STATE.reset()


def test_reviews_tail_read(client, tmp_path):
    import json
    lines = [json.dumps({"ts": str(i), "context": {"stock_code": "069500"}, "decision": {"approved": True}})
             for i in range(300)]
    (tmp_path / "reviews.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    items = client.get("/api/reviews?limit=5").json()["items"]
    assert [i["ts"] for i in items] == ["299", "298", "297", "296", "295"]
