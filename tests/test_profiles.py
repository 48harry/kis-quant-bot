import json

import pandas as pd
import pytest

import kis_auth as real_or_fake_ka  # noqa: F401  (conftest 가 가짜로 대체)
import main
from strategy_builder.core import data_fetcher
from strategy_builder.core.signal import Action
from strategy_builder.runtime import BOT_STATE, BotSettings, profile
from strategy_builder.runtime import settings as settings_mod
from strategy_builder.runtime.logfiles import resolve_log_dir
from tests.conftest import dashboard_client


# ---------------------------------------------------------------------------
# 프로필 경로·기본값
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("env,expected", [("real", "real"), ("prod", "real"), ("demo", "demo"), ("vps", "demo"),
                                          ("", "demo"), (None, "demo")])
def test_normalize(env, expected):
    assert profile.normalize(env) == expected


def test_paths_ports_and_log_dir_per_profile(monkeypatch):
    monkeypatch.delenv("LOG_DIR", raising=False)
    monkeypatch.delenv("DASHBOARD_PORT_DEMO", raising=False)
    monkeypatch.delenv("DASHBOARD_PORT_REAL", raising=False)
    for env, port in (("demo", 8100), ("real", 8101)):
        monkeypatch.setenv("KIS_ENV", env)
        assert profile.current() == env and profile.port() == port
        assert profile.settings_path().name == f"bot_settings.{env}.json"
        assert resolve_log_dir().parts[-2:] == ("logs", env)
        assert profile.other() == ("real" if env == "demo" else "demo")


def test_order_cap_default_and_ceiling(monkeypatch):
    monkeypatch.delenv("MAX_ORDER_AMOUNT", raising=False)
    # 기본 상한: 실전 10만원 / 모의 제한 없음, 최대치: 실전 100만원 / 모의 제한 없음
    assert profile.max_order_amount("real") == 100_000 and profile.max_order_amount("demo") == 0
    assert profile.order_ceiling("real") == 1_000_000 and profile.order_ceiling("demo") == 0
    # .env MAX_ORDER_AMOUNT = 최대치. 기본 상한은 최대치를 넘지 않는다
    monkeypatch.setenv("MAX_ORDER_AMOUNT", "50000")
    assert profile.order_ceiling("real") == 50_000 and profile.max_order_amount("real") == 50_000
    assert profile.order_ceiling("demo") == 0  # 최대치는 실전 전용 (.env 는 두 계좌가 같이 읽음)
    for bad in ("0", "-1"):  # 0·음수로 실전 최대치가 풀리지 않는다 (기본 최대치)
        monkeypatch.setenv("MAX_ORDER_AMOUNT", bad)
        assert profile.order_ceiling("real") == 1_000_000 and profile.max_order_amount("real") == 100_000
    monkeypatch.setenv("MAX_ORDER_AMOUNT", "abc")  # 오타는 가장 낮은 기본 상한으로 (최대치를 낮추려던 값일 수 있다)
    assert profile.order_ceiling("real") == 100_000 and profile.max_order_amount("real") == 100_000


def test_real_defaults_fit_small_account(monkeypatch, tmp_path):
    monkeypatch.setattr(settings_mod, "DEFAULT_PATH", None)
    monkeypatch.setattr(profile, "PROJECT_ROOT", tmp_path)
    monkeypatch.setenv("KIS_ENV", "real")
    s = BotSettings.load()
    assert s.watchlist == {"229200": "KODEX 코스닥150"} and s.scalp_order_amount == 90_000
    assert s.max_position_pct == 100.0
    s.save()
    assert (tmp_path / "config" / "bot_settings.real.json").exists()
    monkeypatch.setenv("KIS_ENV", "demo")
    assert BotSettings.load().watchlist == {"069500": "KODEX 200"}  # 실전 파일과 분리


def test_demo_reads_legacy_settings_file(monkeypatch, tmp_path):
    monkeypatch.setattr(settings_mod, "DEFAULT_PATH", None)
    monkeypatch.setattr(profile, "PROJECT_ROOT", tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "bot_settings.json").write_text(json.dumps({"rsi_buy_threshold": 22}), encoding="utf-8")
    monkeypatch.setenv("KIS_ENV", "demo")
    assert BotSettings.load().rsi_buy_threshold == 22
    monkeypatch.setenv("KIS_ENV", "real")
    assert BotSettings.load().rsi_buy_threshold == 30  # 실전은 예전 공용 파일을 읽지 않음


# ---------------------------------------------------------------------------
# 주문 금액 상한
# ---------------------------------------------------------------------------

def test_cap_order_qty(monkeypatch):
    monkeypatch.setattr(main, "MAX_ORDER_AMOUNT", 100_000)
    assert main.cap_order_qty(9, 14_215) == 7
    assert main.cap_order_qty(3, 14_215) == 3
    assert main.cap_order_qty(1, 110_000) == 0
    monkeypatch.setattr(main, "MAX_ORDER_AMOUNT", 0)
    assert main.cap_order_qty(50, 110_000) == 50


class Exec:
    env_dv = "real"

    def __init__(self):
        self.calls = []
        self.position_manager = type("PM", (), {"get_positions": lambda s, refresh=False: None,
                                                "get_holding_quantity": lambda s, c: 0,
                                                "fresh_holding_quantity": lambda s, c: 0,
                                                "get_position": lambda s, c: None})()

    def execute_signal(self, signal, verify_holding=True):
        self.calls.append((signal.action, signal.quantity))
        return pd.DataFrame([{"ODNO": "1"}])


def _scalp_client(monkeypatch, cap, order_amount):
    from datetime import datetime

    from strategy_builder.strategies import ScalpParams
    p = ScalpParams(fast_sec=5, slow_sec=20, breakout_sec=20, trend_sec=0, min_imbalance=0, order_amount=order_amount)
    monkeypatch.setattr(main, "STRATEGY", "scalp")
    monkeypatch.setattr(main, "SCALP_PARAMS", p)
    monkeypatch.setattr(main, "MAX_ORDER_AMOUNT", cap)
    monkeypatch.setattr(main, "MAX_POSITION_PCT", 100.0)
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: {"total_eval": 10_000_000})
    monkeypatch.setattr(data_fetcher, "get_buyable_amount", lambda c, p, e: {"quantity": 1000})
    clock = {"t": datetime(2026, 9, 29, 10, 0).timestamp()}
    monkeypatch.setattr(main.time, "time", lambda: clock["t"])
    BOT_STATE.reset()
    ex = Exec()
    c = main.SignalClient("229200", "KODEX 코스닥150", ex, main.KillSwitch(ex), None)
    return c, ex, clock


def _run(c, clock, prices):
    for px in prices:
        c.on_tick(px, {"total_bid_volume": 1, "total_ask_volume": 1, "bid_prices": [px - 5], "ask_prices": [px + 5]})
        clock["t"] += 1


def test_scalp_buy_is_capped_to_max_order_amount(monkeypatch):
    c, ex, clock = _scalp_client(monkeypatch, cap=100_000, order_amount=1_000_000)
    _run(c, clock, [14_000] * 25 + [14_215])
    assert ex.calls == [(Action.BUY, 7)]  # 100만원 설정이어도 상한 10만원 → 7주
    assert c.scalper.position.qty == 7


def test_scalp_blocks_when_one_share_exceeds_cap(monkeypatch):
    c, ex, clock = _scalp_client(monkeypatch, cap=100_000, order_amount=1_000_000)
    _run(c, clock, [109_000] * 25 + [110_000])
    assert ex.calls == [] and "주문 상한" in c.scalper.last_block


def _signal_events():
    return [e for e in BOT_STATE.snapshot()["events"] if e["kind"] == "signal"]


def test_scalp_blocked_buy_signal_is_reported(monkeypatch, caplog):
    """주문 전 확인에서 막힌 매수 신호는 이벤트·로그로 남는다.

    2026-10-12 실전: KODEX 200(1주 약 10.4만원) 매수 신호가 주문 상한 10만원에 조용히 막혀 무매매 원인이 안 보였다.
    """
    c, ex, clock = _scalp_client(monkeypatch, cap=100_000, order_amount=1_000_000)
    with caplog.at_level("INFO", logger="main"):
        _run(c, clock, [109_000] * 25 + [110_000])
    events = _signal_events()
    assert ex.calls == [] and len(events) == 1
    assert events[0]["code"] == "229200"
    assert "KODEX 코스닥150" in events[0]["message"] and "주문 상한(100,000원) 초과" in events[0]["message"]
    assert any("KODEX 코스닥150" in r.getMessage() and "주문 상한(100,000원) 초과" in r.getMessage()
               for r in caplog.records)


def test_scalp_blocked_buy_signal_report_is_rate_limited(monkeypatch):
    """같은 사유로 다시 막히면 10분 안에는 다시 알리지 않는다 (막힌 뒤 300초마다 신호가 다시 나도 이벤트가 쌓이지 않게)."""
    c, ex, clock = _scalp_client(monkeypatch, cap=100_000, order_amount=1_000_000)
    _run(c, clock, [109_000] * 25 + [110_000])
    clock["t"] += 300  # 주문 상한 대기(300초)가 끝난 뒤 다시 돌파 → 첫 알림 뒤 약 6분
    _run(c, clock, [110_000] * 25 + [111_000])
    assert ex.calls == [] and c.scalper.last_block.startswith("1주 가격이 주문 상한") and len(_signal_events()) == 1
    clock["t"] += 600  # 첫 알림 뒤 10분이 지나면 다시 알린다
    _run(c, clock, [111_000] * 25 + [112_000])
    assert ex.calls == [] and len(_signal_events()) == 2


# ---------------------------------------------------------------------------
# 대시보드
# ---------------------------------------------------------------------------

@pytest.fixture
def real_client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings_mod, "DEFAULT_PATH", tmp_path / "bot_settings.real.json")
    monkeypatch.setenv("KIS_ENV", "real")
    monkeypatch.setattr(main, "ENV_DV", "real")
    monkeypatch.setattr(main, "MAX_ORDER_AMOUNT", 100_000)
    monkeypatch.delenv("DASHBOARD_TOKEN", raising=False)
    monkeypatch.delenv("DASHBOARD_PEER_URL", raising=False)
    BOT_STATE.reset()
    from dashboard.app import app
    with dashboard_client(app) as c:
        yield c


def test_real_dashboard_status_and_peer(real_client):
    s = real_client.get("/api/status").json()
    assert s["profile"] == "real" and s["is_real"] and s["profile_label"] == "실전투자"
    assert s["peer_label"] == "모의투자" and s["peer_url"].endswith(":8100")
    assert s["max_order_amount"] == 100_000
    assert s["settings"]["watchlist"] == {"229200": "KODEX 코스닥150"}


def test_health_is_cross_origin_readable_only_for_peer(real_client):
    ok = real_client.get("/api/health", headers={"Origin": "http://127.0.0.1:8100"})
    assert ok.json()["profile"] == "real"
    assert ok.headers.get("access-control-allow-origin") == "http://127.0.0.1:8100"
    evil = real_client.get("/api/health", headers={"Origin": "http://evil.example"})
    assert "access-control-allow-origin" not in evil.headers


def test_real_settings_reject_order_amount_above_cap(real_client):
    body = real_client.get("/api/settings").json()["settings"]
    r = real_client.put("/api/settings", json={**body, "scalp_order_amount": 500_000})
    assert r.status_code == 400 and "주문 상한" in r.json()["detail"]
    assert real_client.put("/api/settings", json={**body, "scalp_order_amount": 80_000}).status_code == 200


def test_real_start_still_requires_confirmation(real_client, monkeypatch):
    async def fake(stop_event, *, daily=False):
        await stop_event.wait()
        return "stopped"

    monkeypatch.setattr(main, "run_bot", fake)
    assert real_client.post("/api/bot/start", json={}).status_code == 400
    assert real_client.post("/api/bot/start", json={"confirm": "실전 시작"}).status_code == 200
    real_client.post("/api/bot/stop")


# ---------------------------------------------------------------------------
# 토큰 파일 분리
# ---------------------------------------------------------------------------

def test_token_files_are_per_server(tmp_path, monkeypatch):
    import importlib
    import os
    import sys

    real_ka = sys.modules.pop("kis_auth")
    try:
        cfg = tmp_path / "cfg"
        cfg.mkdir()
        (cfg / "kis_devlp.yaml").write_text('my_app: a\nmy_sec: b\npaper_app: c\npaper_sec: d\nmy_htsid: h\n'
                                            'my_acct_stock: "1"\nmy_paper_stock: "2"\nmy_prod: "01"\nmy_agent: x\n',
                                            encoding="utf-8")
        monkeypatch.setenv("KIS_CONFIG_DIR", str(cfg))
        ka = importlib.import_module("kis_auth")
        assert not any(p.name.startswith("KIS2") for p in cfg.iterdir())  # import 만으로 파일 생성 안 함
        ka.save_token("TOK-VPS", "2099-01-01 00:00:00", "vps")
        ka.save_token("TOK-PROD", "2099-01-01 00:00:00", "prod")
        assert os.path.basename(ka.token_path("vps")).endswith("-vps")
        assert ka.read_token("vps") == "TOK-VPS" and ka.read_token("prod") == "TOK-PROD"
        # 예전 공용 파일(KIS날짜)도 같은 서버용이면 읽는다
        os.remove(ka.token_path("prod"))
        with open(ka.token_tmp, "w", encoding="utf-8") as f:
            f.write("token: OLD\nvalid-date: 2099-01-01 00:00:00\nsvr: prod\n")
        assert ka.read_token("prod") == "OLD" and ka.read_token("vps") == "TOK-VPS"
    finally:
        sys.modules.pop("kis_auth", None)
        sys.modules["kis_auth"] = real_ka


# ---------------------------------------------------------------------------
# 대시보드에서 1회 주문 상한 변경
# ---------------------------------------------------------------------------

def test_real_cap_change_requires_confirm_only_when_raising(real_client):
    body = real_client.get("/api/settings").json()["settings"]
    assert body["max_order_amount"] == 100_000
    up = {**body, "max_order_amount": 300_000, "scalp_order_amount": 250_000}
    r = real_client.put("/api/settings", json=up)
    assert r.status_code == 400 and "상한 변경" in r.json()["detail"]
    r = real_client.put("/api/settings", json={**up, "confirm": "상한 변경"})
    assert r.status_code == 200 and r.json()["settings"]["max_order_amount"] == 300_000
    assert main.MAX_ORDER_AMOUNT == 300_000  # 운영 중 즉시 반영
    s = real_client.get("/api/status").json()
    assert s["max_order_amount"] == 300_000 and s["max_order_ceiling"] == 1_000_000
    assert any("상한 변경" in e["message"] for e in s["bot"]["events"])
    down = {**body, "max_order_amount": 50_000, "scalp_order_amount": 40_000}
    assert real_client.put("/api/settings", json=down).status_code == 200  # 내리는 건 확인 불필요


@pytest.mark.parametrize("patch,msg", [
    ({"max_order_amount": 0}, "0(제한 없음)"),
    ({"max_order_amount": 2_000_000, "confirm": "상한 변경"}, "1,000,000원 이하"),
    ({"max_order_amount": 50_000}, "1회 매수 금액"),  # 매수 금액 9만원 > 상한 5만원
])
def test_real_cap_validation(real_client, patch, msg):
    body = real_client.get("/api/settings").json()["settings"]
    r = real_client.put("/api/settings", json={**body, **patch})
    assert r.status_code == 400 and msg in r.json()["detail"]


def test_real_settings_file_without_cap_gets_default(monkeypatch, tmp_path):
    f = tmp_path / "bot_settings.real.json"
    f.write_text(json.dumps({"watchlist": {"229200": "KODEX 코스닥150"}, "scalp_order_amount": 90_000}),
                 encoding="utf-8")
    monkeypatch.setenv("KIS_ENV", "real")
    monkeypatch.delenv("MAX_ORDER_AMOUNT", raising=False)
    assert BotSettings.load(f).max_order_amount == 100_000  # 예전 파일이 '제한 없음' 으로 읽히지 않음


def test_demo_cap_zero_means_unlimited(monkeypatch):
    monkeypatch.setenv("KIS_ENV", "demo")
    monkeypatch.delenv("MAX_ORDER_AMOUNT", raising=False)
    s = BotSettings.defaults_for("demo")
    assert s.max_order_amount == 0 and s.validate_for_profile("demo") is s


def test_overnight_budget_ceiling_rules(monkeypatch):
    """오버나잇 예산 최대치: 실전만 .env OVERNIGHT_MAX_BUDGET (MAX_ORDER_AMOUNT 와 같은 해석), 모의는 제한 없음."""
    monkeypatch.delenv("OVERNIGHT_MAX_BUDGET", raising=False)
    assert profile.overnight_budget_ceiling("demo") == 0
    assert profile.overnight_budget_ceiling("real") == profile.REAL_DEFAULT_OVERNIGHT_BUDGET_CEILING == 1_000_000
    for raw, want in [("500,000", 500_000), ("0", 1_000_000), ("50만", 100_000)]:
        monkeypatch.setenv("OVERNIGHT_MAX_BUDGET", raw)
        assert profile.overnight_budget_ceiling("real") == want
