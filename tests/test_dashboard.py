import asyncio
import json
import logging
import re
import shutil
import subprocess
from pathlib import Path

import pandas as pd
import pytest

import main
from strategy_builder.core import data_fetcher
from strategy_builder.runtime import BOT_STATE, BotSettings, SettingsError


async def _fake_run_bot(stop_event, *, daily=False):
    BOT_STATE.set_status("running")
    await stop_event.wait()
    BOT_STATE.set_status("stopped")
    return "stopped"


# ---------------------------------------------------------------------------
# 상태 / 정적 파일
# ---------------------------------------------------------------------------

def test_status_and_index(client):
    s = client.get("/api/status").json()
    assert s["env_dv"] == "demo" and s["is_real"] is False and s["running"] is False
    assert s["bot"]["status"] == "stopped" and s["settings"]["watchlist"] == {"069500": "KODEX 200"}
    html = client.get("/")
    assert html.status_code == 200 and "자동매매 대시보드" in html.text
    assert client.get("/static/app.js").status_code == 200


def test_token_required_when_configured(client, monkeypatch):
    monkeypatch.setenv("DASHBOARD_TOKEN", "secret")
    assert client.get("/api/status").status_code == 401
    assert client.get("/api/status", headers={"X-Dashboard-Token": "wrong"}).status_code == 401
    assert client.get("/api/status", headers={"X-Dashboard-Token": "secret"}).status_code == 200


# ---------------------------------------------------------------------------
# 시작 / 정지
# ---------------------------------------------------------------------------

def test_start_stop_bot(client, monkeypatch):
    monkeypatch.setattr(main, "run_bot", _fake_run_bot)
    assert client.post("/api/bot/start", json={}).json()["ok"]
    assert client.get("/api/status").json()["running"] is True
    assert client.post("/api/bot/start", json={}).status_code == 409
    assert client.post("/api/bot/stop").json()["ok"]
    s = client.get("/api/status").json()
    assert s["running"] is False and s["bot"]["status"] == "stopped"


def test_real_mode_requires_confirmation(client, monkeypatch):
    monkeypatch.setattr(main, "run_bot", _fake_run_bot)
    monkeypatch.setattr(main, "ENV_DV", "real")
    r = client.post("/api/bot/start", json={})
    assert r.status_code == 400 and "실전 시작" in r.json()["detail"]
    assert client.post("/api/bot/start", json={"confirm": "실전 시작"}).status_code == 200
    client.post("/api/bot/stop")


def test_bot_error_is_reported_in_status(client, monkeypatch):
    async def failing(stop_event, *, daily=False):
        raise SystemExit("KIS 인증 실패 - 테스트")
    monkeypatch.setattr(main, "run_bot", failing)
    client.post("/api/bot/start", json={})
    for _ in range(50):
        s = client.get("/api/status").json()
        if not s["running"]:
            break
    assert s["bot"]["status"] == "error" and "인증 실패" in s["bot"]["status_msg"]


# ---------------------------------------------------------------------------
# 설정
# ---------------------------------------------------------------------------

def test_settings_roundtrip_and_live_apply(client, tmp_path):
    body = client.get("/api/settings").json()["settings"]
    body.update(rsi_buy_threshold=25, kill_switch_loss_pct=2, watchlist={"005930": "삼성전자", "069500": "KODEX 200"})
    r = client.put("/api/settings", json=body)
    assert r.status_code == 200 and r.json()["restart_required"] is False  # 정지 중엔 재시작 불필요
    assert main.RSI_BUY_THRESHOLD == 25 and main.KILL_SWITCH_LOSS_RATE == pytest.approx(-0.02)
    assert main.WATCHLIST == {"005930": "삼성전자", "069500": "KODEX 200"}
    saved = json.loads((tmp_path / "bot_settings.json").read_text(encoding="utf-8"))
    assert saved["rsi_buy_threshold"] == 25


def test_settings_market_stance_checkbox_applies_live(client):
    """시장 스탠스(scalp_stance)는 1단계 칸의 체크박스 - 기본 꺼짐, 저장하면 재시작 없이 엔진 파라미터로 간다.
    시장 기준 종목 칸은 하락 국면과 시장 스탠스가 함께 쓴다 (둘 중 하나라도 켜지면 진하게)."""
    html = client.get("/").text
    stage1 = re.search(r"<legend>1단계[^<]*</legend>.*?</fieldset>", html, re.S).group(0)
    assert re.search(r'<label class="check" data-when="scalp"><input type="checkbox" name="scalp_stance">', stage1)
    assert re.search(r'<label data-when="ref">시장 기준 종목<input[^>]*name="scalp_regime_ref"', stage1)
    js = client.get("/static/app.js").text
    assert '"scalp_stance"' in re.search(r"const BOOL_FIELDS = \[(.*?)\];", js, re.S).group(1)
    assert "cond.ref = scalp && (cond.regime || f.scalp_stance.checked)" in js
    body = client.get("/api/settings").json()["settings"]
    assert body["scalp_stance"] is False  # 기본 끔 (research-log §2-18)
    r = client.put("/api/settings", json={**body, "scalp_stance": True})
    assert r.status_code == 200 and r.json()["restart_required"] is False
    assert r.json()["settings"]["scalp_stance"] is True and main.SCALP_PARAMS.stance is True


@pytest.mark.skipif(shutil.which("node") is None, reason="node 가 없어 화면 코드를 돌려 보지 못함")
def test_stance_alert_chip_js():
    """경고 줄의 시장 스탠스 칩: 급락은 경고, 약세는 정보, 효과 없는 등급·꺼짐·정지 중은 없음 (가짜 DOM 에서 app.js 를 돌린다)."""
    here = Path(__file__).parent
    r = subprocess.run(["node", str(here / "js" / "stance_alert_check.js"), str(here.parent / "dashboard" / "static" / "app.js")],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.strip() == "OK"


def test_settings_restart_required_while_running(client, monkeypatch):
    monkeypatch.setattr(main, "run_bot", _fake_run_bot)
    client.post("/api/bot/start", json={})
    body = client.get("/api/settings").json()["settings"]
    body["watchlist"] = {"005930": "삼성전자"}
    assert client.put("/api/settings", json=body).json()["restart_required"] is True
    client.post("/api/bot/stop")


@pytest.mark.parametrize("patch,msg,field", [
    ({"watchlist": {"12345": "x"}}, "종목코드", "watchlist"),
    ({"watchlist": {}}, "비어", "watchlist"),
    ({"rsi_buy_threshold": 0}, "RSI", "rsi_buy_threshold"),
    ({"kill_switch_loss_pct": 80}, "킬 스위치", "kill_switch_loss_pct"),
    ({"scalp_fast_sec": 120, "scalp_slow_sec": 60}, "빠른 EMA", "scalp_fast_sec"),
    ({"scalp_order_amount": 5_000}, "1회 매수 금액", "scalp_order_amount"),
])
def test_settings_validation(client, patch, msg, field):
    """400 오류는 문제 필드를 X-Error-Field 헤더로 알려 화면이 그 탭·칸으로 이동한다"""
    body = client.get("/api/settings").json()["settings"]
    body.update(patch)
    r = client.put("/api/settings", json=body)
    assert r.status_code == 400 and msg in r.json()["detail"]
    assert r.headers.get("X-Error-Field") == field


def test_settings_rejects_unknown_fields():
    with pytest.raises(SettingsError):
        BotSettings.from_dict({"foo": 1})


# ---------------------------------------------------------------------------
# 계좌 / 킬 스위치 / 로그 / 검토
# ---------------------------------------------------------------------------

def _fake_account(monkeypatch):
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: {"deposit": 5_000_000, "total_eval": 10_000_000})
    monkeypatch.setattr(data_fetcher, "get_holdings", lambda env: pd.DataFrame([{
        "stock_code": "069500", "stock_name": "KODEX 200", "quantity": 3, "avg_price": 109000.0,
        "current_price": 110000, "eval_amount": 330000, "profit_loss": 3000, "profit_rate": 0.92}]))
    monkeypatch.setattr(data_fetcher, "get_holdings_checked", lambda env: pd.DataFrame([{
        "stock_code": "069500", "stock_name": "KODEX 200", "quantity": 3, "avg_price": 109000.0,
        "current_price": 110000, "eval_amount": 330000, "profit_loss": 3000, "profit_rate": 0.92}]))
    monkeypatch.setattr(data_fetcher, "get_pending_orders", lambda env: (pd.DataFrame(), True))


def test_account(client, monkeypatch):
    _fake_account(monkeypatch)
    a = client.get("/api/account?force=true").json()
    assert a["deposit"]["total_eval"] == 10_000_000 and a["holdings"][0]["quantity"] == 3
    assert a["pending"] == [] and a["pending_ok"] is True


def test_manual_kill_switch_requires_confirm_and_liquidates(client, monkeypatch):
    _fake_account(monkeypatch)
    sold = []

    class Exec:
        env_dv = "demo"

        def execute_signal(self, s, verify_holding=True):
            sold.append((s.stock_code, s.quantity))
            return pd.DataFrame([{"ODNO": "1"}])

    monkeypatch.setattr(main, "OrderExecutor", lambda env_dv: Exec())
    main.KILL_SWITCH_EVENT.clear()
    assert client.post("/api/kill-switch", json={"confirm": "no"}).status_code == 400
    r = client.post("/api/kill-switch", json={"confirm": "전량매도"}).json()
    assert r["ok"] and sold == [("069500", 3)]
    events = client.get("/api/status").json()["bot"]["events"]
    assert any(e["kind"] == "kill_switch" for e in events)
    main.KILL_SWITCH_EVENT.clear()


def test_logs_incremental(client):
    logging.getLogger("test").warning("대시보드 로그 테스트")
    first = client.get("/api/logs").json()
    assert any("대시보드 로그 테스트" in l["message"] for l in first["lines"])
    again = client.get(f"/api/logs?after={first['last_seq']}").json()
    assert again["lines"] == []


def test_reviews_tail(client, tmp_path):
    rec = {"ts": "2026-09-28T10:00:00", "context": {"stock_code": "069500", "stock_name": "K", "price": 1, "rsi14": 25},
           "decision": {"approved": True, "confidence": 0.7, "source": "local", "reasons": ["a"]}}
    (tmp_path / "reviews.jsonl").write_text(json.dumps(rec, ensure_ascii=False) + "\n{broken\n", encoding="utf-8")
    items = client.get("/api/reviews").json()["items"]
    assert len(items) == 1 and items[0]["approved"] is True and items[0]["rsi"] == 25


# ---------------------------------------------------------------------------
# 서비스 루프 (main.run_bot) - 정지 요청이 대기/세션 중 모두 즉시 반영되는지
# ---------------------------------------------------------------------------

def test_run_bot_stops_while_waiting_for_market(monkeypatch):
    monkeypatch.setattr(main, "is_market_open", lambda now=None: False)
    BOT_STATE.reset()

    async def run():
        stop = asyncio.Event()
        task = asyncio.create_task(main.run_bot(stop, daily=True))
        await asyncio.sleep(0.2)
        assert BOT_STATE.status == "waiting_market"
        stop.set()
        return await asyncio.wait_for(task, 3)

    assert asyncio.run(run()) == "stopped"
    assert BOT_STATE.status == "stopped"


def test_run_bot_session_polls_and_stops(monkeypatch):
    monkeypatch.setattr(main, "is_market_open", lambda now=None: True)
    monkeypatch.setattr(main, "WATCHLIST", {"069500": "KODEX 200"})
    monkeypatch.setattr(data_fetcher, "get_orderbook", lambda c, e: {"current_price": 110000,
                                                                     "total_bid_volume": 1, "total_ask_volume": 1})
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda e: {"total_eval": 10_000_000})
    monkeypatch.setattr(data_fetcher, "get_daily_prices", lambda c, days, env_dv: pd.DataFrame())
    from strategy_builder.core import websocket_manager
    monkeypatch.setattr(websocket_manager, "_ws_manager", websocket_manager.OrderbookWebSocketManager(poll_interval=0.05))
    BOT_STATE.reset()

    async def run():
        stop = asyncio.Event()
        task = asyncio.create_task(main.run_bot(stop, daily=True))
        await asyncio.sleep(0.5)
        snap = BOT_STATE.snapshot()
        stop.set()
        return snap, await asyncio.wait_for(task, 5)

    snap, reason = asyncio.run(run())
    assert reason == "stopped" and snap["status"] == "running"
    assert snap["stocks"][0]["price"] == 110000
    assert snap["kill_switch"]["baseline"] == 10_000_000 and snap["equity"]
    assert BOT_STATE.status == "stopped"


def test_status_incremental_events_and_equity(client):
    """events_after·equity_after 를 주면 새 이벤트·새 자산 점만, 없으면 최신 80건·400점 이하 (2초 폴링 부하 축소)"""
    from strategy_builder.runtime import BOT_STATE

    for i in range(120):
        BOT_STATE.add_event("order", f"주문 {i}", code="069500", ok=i % 2 == 0)
    BOT_STATE.add_event("order", "실패 주문", code="069500", ok=False)
    for i in range(500):
        BOT_STATE._equity.append([1_000 + i, 1_000_000.0 + i])
    full = client.get("/api/status").json()
    bot = full["bot"]
    assert len(bot["events"]) == 80 and bot["event_seq"] == bot["events"][0]["seq"]
    assert full["instance_id"] and client.get("/api/status").json()["instance_id"] == full["instance_id"]
    assert len(bot["equity"]) <= 401 and bot["equity"][-1] == [1_499, 1_000_499.0]
    seq, last_ts = bot["event_seq"], bot["equity"][-1][0]
    same = client.get(f"/api/status?events_after={seq}&equity_after={last_ts}").json()["bot"]
    assert same["events"] == [] and same["equity"] == [] and same["event_seq"] == seq
    BOT_STATE.add_event("system", "새 이벤트")
    BOT_STATE._equity.append([2_000, 999_000.0])
    inc = client.get(f"/api/status?events_after={seq}&equity_after={last_ts}").json()["bot"]
    assert [e["message"] for e in inc["events"]] == ["새 이벤트"] and inc["equity"] == [[2_000, 999_000.0]]
    assert client.get("/api/status?events_after=-1").status_code == 422
    BOT_STATE.reset()  # 화면은 event_seq 가 줄어든 것으로 초기화를 알아챈다
    assert client.get(f"/api/status?events_after={seq}").json()["bot"]["event_seq"] == 0



def test_settings_model_defaults_match_bot_settings():
    """API 모델 기본값이 BotSettings 기본값과 같아야 한다 (필드를 빼고 PUT 하면 다른 값이 저장되는 사고 방지)"""
    from dashboard.schemas import SettingsModel
    from strategy_builder.runtime import BotSettings

    want = BotSettings().to_dict()
    diff = {k: (f.default, want[k]) for k, f in SettingsModel.model_fields.items()
            if not f.is_required() and f.default_factory is None and k in want and f.default != want[k]}
    assert diff == {}
