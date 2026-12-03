import asyncio
import time
from datetime import datetime, timedelta

import pytest

import main
from strategy_builder.core import data_fetcher
from strategy_builder.strategies import ScalpEngine, ScalpParams
from tests.conftest import FakeResp, HttpResp


# ---------------------------------------------------------------------------
# 분봉 워밍업
# ---------------------------------------------------------------------------

def _minutes(n: int, end: datetime, start_price: float = 14_000, step: float = 5):
    return [((end - timedelta(minutes=n - i)).timestamp(), start_price + i * step) for i in range(n)]


def test_seed_skips_trend_warmup_and_ignores_other_days():
    now = datetime.now()
    eng = ScalpEngine(ScalpParams(trend_sec=900, slow_sec=60, breakout_sec=60, min_imbalance=0))
    yesterday = [((now - timedelta(days=1)).timestamp(), 99_999.0)]
    n = eng.seed(_minutes(20, now) + yesterday)
    assert n == 20  # 어제 봉은 제외
    eng.on_tick(now.timestamp(), 14_100)
    assert "준비 중" not in eng.last_block  # 20분치로 채워 추세 필터 대기가 없다
    assert eng.indicators["ema_trend"] is not None


def test_seed_after_live_ticks_is_ignored():
    now = datetime.now()
    eng = ScalpEngine(ScalpParams())
    eng.on_tick(now.timestamp(), 14_000)
    assert eng.seed(_minutes(10, now)) == 0


def test_warmup_message_shows_time_left():
    eng = ScalpEngine(ScalpParams(trend_sec=900, slow_sec=60))
    t0 = datetime.now().replace(hour=10, minute=0, second=0).timestamp()
    for i in range(70):
        eng.on_tick(t0 + i, 14_000)
    assert eng.last_block.startswith("추세 필터 준비 중 (3분") and "남음" in eng.last_block


def test_warm_up_scalper_uses_intraday_minutes(monkeypatch):
    now = datetime.now()
    bars = [(datetime.fromtimestamp(ts), px) for ts, px in _minutes(15, now)]
    monkeypatch.setattr(data_fetcher, "get_intraday_minutes", lambda code, env, **kw: bars)
    monkeypatch.setattr(main, "STRATEGY", "scalp")
    monkeypatch.setattr(main, "SCALP_PARAMS", ScalpParams())

    class Ex:
        env_dv = "demo"

    c = main.SignalClient("229200", "K", Ex(), None, None)
    main.warm_up_scalper(c)
    assert c.scalper._first_ts == bars[0][0].timestamp()


def test_get_intraday_minutes_filters_rows(fake_ka):
    now = datetime.now()
    today, yday = now.strftime("%Y%m%d"), (now - timedelta(days=1)).strftime("%Y%m%d")
    past = (now - timedelta(minutes=3)).strftime("%H%M%S")
    future = (now + timedelta(minutes=3)).strftime("%H%M%S")
    rows = [
        {"stck_bsop_date": today, "stck_cntg_hour": past, "stck_prpr": "14,200"},
        {"stck_bsop_date": today, "stck_cntg_hour": future, "stck_prpr": "14,300"},   # 미래
        {"stck_bsop_date": yday, "stck_cntg_hour": "100000", "stck_prpr": "13,000"},  # 전일
        {"stck_bsop_date": today, "stck_cntg_hour": "200000", "stck_prpr": "14,000"},  # 시간외
        {"stck_cntg_hour": "100000", "stck_prpr": "14,000"},                          # 날짜 없음
    ]
    fake_ka._state["responder"] = lambda *a: FakeResp(ok=True, output2=rows)
    got = data_fetcher.get_intraday_minutes("229200", "real")
    in_session = "090000" <= past <= "153000"
    assert got == ([(datetime.strptime(today + past, "%Y%m%d%H%M%S"), 14_200.0)] if in_session else [])
    assert fake_ka._state["calls"][-1]["tr_id"] == "FHKST03010200"


# ---------------------------------------------------------------------------
# 폴링 주기
# ---------------------------------------------------------------------------

def test_polling_keeps_fixed_cadence(monkeypatch):
    from strategy_builder.core.websocket_manager import OrderbookWebSocketManager

    def slow_orderbook(code, env):
        time.sleep(0.25)  # 조회 250ms
        return {"current_price": 1}

    monkeypatch.setattr(data_fetcher, "get_orderbook", slow_orderbook)
    seen = []

    class C:
        async def send_json(self, data):
            seen.append((time.monotonic(), data["data"]["fetch_ms"]))

    async def run():
        m = OrderbookWebSocketManager(poll_interval=0.5)
        await m.start()
        await m.subscribe_orderbook("229200", C())
        await asyncio.sleep(2.8)
        await m.stop()

    asyncio.run(run())
    gaps = sorted(b[0] - a[0] for a, b in zip(seen, seen[1:], strict=False))
    assert len(seen) >= 4
    # 새 방식: 주기 0.5초 유지. 예전 방식(조회 0.25 + 대기 0.5)이면 0.75초 이상 → 중앙값으로 구분 (부하 여유 0.15초)
    assert gaps[len(gaps) // 2] < 0.65
    assert all(ms >= 200 for _, ms in seen)


# ---------------------------------------------------------------------------
# EGW00215 (원장 초당 한도) 재시도 - 실제 kis_auth 를 임시 설정으로 로드
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("code", ["EGW00215", "EGW00201"])
def test_rate_limit_codes_are_retried(real_ka, monkeypatch, code):
    responses = [HttpResp(500, {"rt_cd": "1", "msg_cd": code, "msg1": "초당 거래건수 초과"}),
                 HttpResp(200, {"rt_cd": "0", "msg_cd": "OK", "msg1": "ok", "output": {"x": 1}})]
    calls = []
    monkeypatch.setattr(real_ka, "_http_get", lambda *a, **k: calls.append(1) or responses.pop(0))
    res = real_ka._url_fetch("/uapi/domestic-stock/v1/trading/inquire-balance", "TTTC8434R", "", {})
    assert res.isOK() and len(calls) == 2


def test_log_analysis_counts_both_rate_codes():
    from strategy_builder.runtime import log_analysis as la
    assert la._RE_RATE.search("KIS 초당 호출 초과(EGW00215) /uapi/a/b - 1.0s 후 재시도 1/3").group("url") == "/uapi/a/b"
    assert la._RE_RATE.search("KIS 초당 호출 초과(EGW00201) /uapi/c - 1.0s").group("url") == "/uapi/c"
