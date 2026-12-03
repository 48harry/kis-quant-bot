from datetime import datetime

import pandas as pd
import pytest

import main
from strategy_builder.core import data_fetcher
from strategy_builder.core.signal import Action
from strategy_builder.runtime import BOT_STATE, BotSettings, SettingsError
from strategy_builder.runtime import settings as settings_mod
from strategy_builder.strategies import ScalpParams
from tests.conftest import dashboard_client

WL = {"069500": "KODEX 200", "114800": "KODEX 인버스", "229200": "KODEX 코스닥150"}


# ---------------------------------------------------------------------------
# 설정
# ---------------------------------------------------------------------------

def test_known_inverse_pairs_are_automatic_and_symmetric():
    s = BotSettings.from_dict({"watchlist": WL})
    assert s.effective_pairs() == {"069500": "114800", "114800": "069500"}  # 229200 짝(251340)은 목록에 없음
    assert BotSettings.from_dict({"watchlist": {"069500": "KODEX 200"}}).effective_pairs() == {}


def test_explicit_pair_overrides_auto_pair():
    s = BotSettings.from_dict({"watchlist": WL, "pairs": {"229200": "114800"}})
    assert s.effective_pairs() == {"229200": "114800", "114800": "229200"}  # 069500↔114800 자동 짝은 건너뜀


@pytest.mark.parametrize("pairs,msg", [
    ({"069500": "999999"}, "관심종목"),
    ({"069500": "069500"}, "자기 자신"),
    ({"069500": "114800", "229200": "114800"}, "하나만"),
])
def test_invalid_pairs_rejected(pairs, msg):
    with pytest.raises(SettingsError, match=msg):
        BotSettings.from_dict({"watchlist": WL, "pairs": pairs})


def test_pairs_and_spread_applied_to_main(monkeypatch):
    monkeypatch.setattr(main, "PAIRS", {})
    s = BotSettings.from_dict({"watchlist": WL, "scalp_max_spread_pct": 0.15})
    s.apply(main)
    assert main.PAIRS["114800"] == "069500" and main.SCALP_PARAMS.max_spread_pct == 0.15


# ---------------------------------------------------------------------------
# 동시 보유 금지
# ---------------------------------------------------------------------------

class Exec:
    env_dv = "demo"

    def __init__(self):
        self.calls = []
        self.position_manager = type("PM", (), {"get_positions": lambda s, refresh=False: None,
                                                "get_holding_quantity": lambda s, c: 0,
                                                "fresh_holding_quantity": lambda s, c: 0,
                                                "get_position": lambda s, c: None})()

    def execute_signal(self, signal, verify_holding=True):
        self.calls.append((signal.stock_code, signal.action))
        return pd.DataFrame([{"ODNO": "1"}])


@pytest.fixture
def pair_env(monkeypatch):
    p = ScalpParams(fast_sec=5, slow_sec=20, breakout_sec=20, trend_sec=0, min_imbalance=0, order_amount=100_000,
                    max_spread_pct=1.0)
    monkeypatch.setattr(main, "STRATEGY", "scalp")
    monkeypatch.setattr(main, "SCALP_PARAMS", p)
    monkeypatch.setattr(main, "MAX_ORDER_AMOUNT", 0)
    monkeypatch.setattr(main, "MAX_POSITION_PCT", 100.0)
    monkeypatch.setattr(main, "PAIRS", {"069500": "114800", "114800": "069500"})
    monkeypatch.setattr(main, "_active_clients", {})
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: {"total_eval": 10_000_000})
    monkeypatch.setattr(data_fetcher, "get_buyable_amount", lambda c, p, e: {"quantity": 10_000})
    clock = {"t": datetime(2026, 9, 29, 10, 0).timestamp()}
    monkeypatch.setattr(main.time, "time", lambda: clock["t"])
    BOT_STATE.reset()
    ex = Exec()
    ks = main.KillSwitch(ex)
    long_c = main.SignalClient("069500", "KODEX 200", ex, ks, None)
    inv_c = main.SignalClient("114800", "KODEX 인버스", ex, ks, None)
    main._active_clients.update({"069500": long_c, "114800": inv_c})
    return long_c, inv_c, ex, clock


def _tick(c, px):
    c.on_tick(px, {"total_bid_volume": 1, "total_ask_volume": 1, "bid_prices": [px - 1], "ask_prices": [px + 1]})


def test_inverse_buy_blocked_while_long_is_held(pair_env):
    long_c, inv_c, ex, clock = pair_env
    for _ in range(25):  # 두 종목 워밍업
        _tick(long_c, 110_000)
        _tick(inv_c, 1_000)
        clock["t"] += 1
    _tick(long_c, 110_100)  # 정방향 돌파 매수
    clock["t"] += 1
    assert long_c.scalper.position is not None
    _tick(inv_c, 1_005)  # 인버스도 돌파했지만 반대 종목 보유 중 → 차단
    assert [c for c, a in ex.calls if a == Action.BUY] == ["069500"]
    assert inv_c.scalper.last_block.startswith("반대 종목(KODEX 200) 보유 중")
    assert inv_c.scalper.position is None


def test_no_block_without_pair(pair_env, monkeypatch):
    long_c, inv_c, ex, clock = pair_env
    monkeypatch.setattr(main, "PAIRS", {})
    for _ in range(25):
        _tick(long_c, 110_000)
        _tick(inv_c, 1_000)
        clock["t"] += 1
    _tick(long_c, 110_100)
    _tick(inv_c, 1_005)
    assert sorted(c for c, a in ex.calls if a == Action.BUY) == ["069500", "114800"]


# ---------------------------------------------------------------------------
# 대시보드
# ---------------------------------------------------------------------------

def test_dashboard_reports_effective_pairs(tmp_path, monkeypatch):
    monkeypatch.setattr(settings_mod, "DEFAULT_PATH", tmp_path / "s.json")
    monkeypatch.setattr(main, "ENV_DV", "demo")
    monkeypatch.setenv("KIS_ENV", "demo")
    monkeypatch.delenv("DASHBOARD_TOKEN", raising=False)
    from dashboard.app import app
    with dashboard_client(app) as c:
        body = c.get("/api/settings").json()["settings"]
        body["watchlist"] = WL
        r = c.put("/api/settings", json=body)
        assert r.status_code == 200
        assert c.get("/api/status").json()["pairs_effective"] == {"069500": "114800", "114800": "069500"}
        bad = c.put("/api/settings", json={**body, "pairs": {"069500": "000000"}})
        assert bad.status_code == 400 and "관심종목" in bad.json()["detail"]
