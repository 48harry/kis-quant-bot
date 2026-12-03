"""
2026-09-29 2차 점검(예외 처리·설정 분리·중복 정리·성능) 회귀 테스트
"""

import asyncio
import json
import threading
import time
from datetime import date

import pandas as pd
import pytest

import main
from strategy_builder import envutil
from strategy_builder.core import data_fetcher, ticks
from strategy_builder.review.context import MarketExtrasCache
from strategy_builder.review.reviewers import LocalReviewer, create_reviewer
from strategy_builder.runtime import BOT_STATE, BotSettings, SettingsError
from strategy_builder.runtime import log_analysis as la
from strategy_builder.runtime import profile
from strategy_builder.runtime import settings as settings_mod
from strategy_builder.strategies import ScalpEngine
from tests.conftest import HttpResp
from tests.test_scalper import FLAT, P, feed

# ---------------------------------------------------------------------------
# 환경변수
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw,expected", [("", 5), ("# 주석", 5), ("abc", 5), ("7", 7), ("7.0", 7), ("99", 5),
                                          ("inf", 5)])
def test_env_int_falls_back_on_bad_values(monkeypatch, raw, expected):
    monkeypatch.setenv("X_TEST", raw)
    assert envutil.env_int("X_TEST", 5, 0, 10) == expected


def test_env_float_and_bool(monkeypatch):
    monkeypatch.setenv("X_F", "nan")
    assert envutil.env_float("X_F", 1.5) == 1.5
    monkeypatch.setenv("X_B", "off")
    assert envutil.env_bool("X_B", True) is False
    monkeypatch.setenv("X_B", "maybe")
    assert envutil.env_bool("X_B", True) is True


def test_bad_reviewer_env_does_not_break_session(monkeypatch):
    monkeypatch.setenv("LOCAL_REVIEW_THRESHOLD", "  # 주석")
    r = create_reviewer("local")
    assert isinstance(r, LocalReviewer) and r.threshold == 0.5


def test_dashboard_port_is_per_account(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PORT_REAL", "9101")
    monkeypatch.setenv("DASHBOARD_PORT_DEMO", "oops")
    assert profile.port("real") == 9101 and profile.port("demo") == 8100


# ---------------------------------------------------------------------------
# 설정 파일
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("content", ["[]", "null", '"x"'])
def test_settings_file_not_object(tmp_path, monkeypatch, content):
    path = tmp_path / "s.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(SettingsError):
        BotSettings.load(path)


def test_settings_save_failure_returns_message(client, monkeypatch):
    def boom(self, path=None):
        raise PermissionError("locked")

    monkeypatch.setattr(BotSettings, "save", boom)
    body = client.get("/api/settings").json()["settings"]
    r = client.put("/api/settings", json=body)
    assert r.status_code == 500 and "저장하지 못했습니다" in r.json()["detail"]


# ---------------------------------------------------------------------------
# 로그 분석 (증분)
# ---------------------------------------------------------------------------

def _line(**kw):
    return json.dumps(kw, ensure_ascii=False) + "\n"


def test_log_analysis_reads_only_new_lines_and_detects_replacement(tmp_path):
    la.clear_cache()
    today = date.today().isoformat()
    err = tmp_path / f"errors-{today}.jsonl"
    err.write_text(_line(level="ERROR", logger="m", msg="오류 1") + "123\n", encoding="utf-8")  # 객체 아닌 줄
    assert la.analyze(tmp_path)["error_groups_total"] == 1
    with err.open("a", encoding="utf-8") as f:
        f.write(_line(level="ERROR", logger="m", msg="다른 오류 abc"))
        f.write('{"level": "ERROR", "logg')  # 쓰는 중인 줄은 다음에
    r = la.analyze(tmp_path)
    assert r["error_groups_total"] == 2
    err.write_text(_line(level="WARNING", logger="m", msg="새 파일"), encoding="utf-8")  # 교체(작아짐)
    assert la.analyze(tmp_path)["error_groups_total"] == 1


def test_log_analysis_counts_levels_without_json(tmp_path):
    la.clear_cache()
    today = date.today().isoformat()
    (tmp_path / f"bot-{today}.jsonl").write_text(
        "".join(_line(ts="t", level=lv, msg="x") for lv in ["INFO", "INFO", "ERROR"]), encoding="utf-8")
    assert la.analyze(tmp_path)["levels"] == {"INFO": 2, "ERROR": 1}


# ---------------------------------------------------------------------------
# 대시보드
# ---------------------------------------------------------------------------

def test_reviews_endpoint_tolerates_bad_lines(client, tmp_path):
    (tmp_path / "reviews.jsonl").write_text(
        '{"ts": "1", "context": null, "decision": null}\n123\n{broken\n'
        '{"ts": "2", "context": {"stock_code": "069500"}, "decision": {"approved": true}}\n', encoding="utf-8")
    items = client.get("/api/reviews").json()["items"]
    assert [i["ts"] for i in items] == ["2", "1"]


def test_reviews_endpoint_path_is_directory(client, tmp_path, monkeypatch):
    monkeypatch.setattr(main, "REVIEW_LOG_PATH", str(tmp_path))
    assert client.get("/api/reviews").json()["items"] == []


def test_account_failure_is_503_not_empty(client, monkeypatch):
    import dashboard.controller as ctrl

    async def noauth(self):
        return None

    monkeypatch.setattr(ctrl.BotController, "_ensure_auth", noauth)
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: {"total_eval": 1})
    monkeypatch.setattr(data_fetcher, "get_holdings_checked", lambda env: None)  # KIS 장애
    monkeypatch.setattr(data_fetcher, "get_pending_orders", lambda env: (pd.DataFrame(), False))
    r = client.get("/api/account?force=true")
    assert r.status_code == 503 and "계좌 조회 실패" in r.json()["detail"]


def test_status_equity_is_thinned(client):
    for i in range(2000):
        BOT_STATE.record_equity(1_000_000 + (-50_000 if i == 777 else i))
    eq = client.get("/api/status").json()["bot"]["equity"]
    assert len(eq) <= 402 and min(p[1] for p in eq) == 950_000  # 최저점(킬 스위치 근접)은 유지


# ---------------------------------------------------------------------------
# KIS 계층
# ---------------------------------------------------------------------------

def test_token_save_failure_keeps_token(real_ka, monkeypatch):
    body = {"access_token": "NEW", "access_token_token_expired": "2099-01-01 00:00:00"}
    monkeypatch.setattr(real_ka.requests, "post", lambda *a, **k: HttpResp(200, body))

    def locked(*a, **k):
        raise PermissionError("locked")

    monkeypatch.setattr(real_ka, "save_token", locked)
    monkeypatch.setattr(real_ka, "_read_token_entry", lambda svr="prod": None)
    assert real_ka.auth("vps") is True and real_ka.getTREnv().my_token == "NEW"


def test_debug_headers_are_masked(real_ka):
    m = real_ka._masked({"appkey": "a", "appsecret": "b", "authorization": "Bearer t", "tr_id": "X"})
    assert m == {"appkey": "***", "appsecret": "***", "authorization": "***", "tr_id": "X"}
    with pytest.raises(ValueError):
        real_ka._svr_keys("nope")


def test_array_body_is_parse_failure_not_crash(real_ka, monkeypatch):
    monkeypatch.setattr(real_ka, "_http_get", lambda *a, **k: HttpResp(200, [1, 2]))
    res = real_ka._url_fetch("/x", "TTTC8434R", "", {})
    assert not res.isOK()


def test_tr_id_and_account_helpers():
    assert data_fetcher.tr_id_for("TTTC8434R", "demo") == "VTTC8434R"
    assert data_fetcher.tr_id_for("TTTC8434R", " real ") == "TTTC8434R"

    class T:
        my_acct, my_prod = "12345678", "01"

    assert data_fetcher.account_params(T) == {"CANO": "12345678", "ACNT_PRDT_CD": "01"}


def test_tick_rules_shared():
    assert ticks.tick_size(14_245, etf=True) == 5 and ticks.tick_size(14_245) == 10
    assert ticks.is_etf_name("KODEX 200") and not ticks.is_etf_name("삼성전자")
    assert ticks.round_to_tick(41_030, up=False) == 41_000 and ticks.round_to_tick(41_031, up=True, etf=True) == 41_035


# ---------------------------------------------------------------------------
# 캐시·엔진
# ---------------------------------------------------------------------------

def test_market_extras_not_cached_when_empty_and_single_flight():
    calls = {"n": 0}

    def news(code, env):
        calls["n"] += 1
        time.sleep(0.05)
        return []

    cache = MarketExtrasCache(news, lambda c, e: pd.DataFrame())
    cache.get("A", "demo")
    cache.get("A", "demo")
    assert calls["n"] == 2  # 빈 결과(조회 실패일 수 있음)는 캐시하지 않음

    calls["n"] = 0
    full = MarketExtrasCache(lambda c, e: (calls.__setitem__("n", calls["n"] + 1), time.sleep(0.05), ["뉴스"])[2],
                             lambda c, e: pd.DataFrame({"x": [1]}))
    threads = [threading.Thread(target=full.get, args=("B", "demo")) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert calls["n"] == 1  # 동시에 5번 요청해도 조회는 한 번


def test_pnl_today_running_total_matches_trades():
    eng = ScalpEngine(P)
    feed(eng, FLAT + [100_100, 100_450] + [100_000] * 20 + [100_300, 99_900])
    assert eng.trades and eng.realized_pnl_today() == pytest.approx(sum(t.pnl for t in eng.trades))


def test_review_log_rotation_failure_keeps_writing(tmp_path, monkeypatch):
    from strategy_builder.review import log as rlog
    from strategy_builder.review.context import TradeContext  # noqa: F401
    from strategy_builder.review.reviewers import ReviewDecision

    monkeypatch.setattr(rlog, "MAX_BYTES", 10)
    path = tmp_path / "r.jsonl"
    path.write_text("x" * 100, encoding="utf-8")

    def locked(*a, **k):
        raise PermissionError("in use")

    monkeypatch.setattr(rlog.os, "replace", locked)

    class Ctx:
        def to_dict(self):
            return {"stock_code": "A"}

    rlog.DecisionLogger(path).write(Ctx(), ReviewDecision(True, 0.5, "t", []))
    assert path.read_text(encoding="utf-8").endswith("\n") and '"stock_code": "A"' in path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 세션
# ---------------------------------------------------------------------------

def test_trading_day_failure_cached_briefly(monkeypatch):
    main._trading_day_cache.clear()
    calls = []
    monkeypatch.setattr(data_fetcher, "get_is_trading_day", lambda d, env: calls.append(d) or None)
    clock = {"t": 1000.0}
    monkeypatch.setattr(main.time, "monotonic", lambda: clock["t"])
    day = date(2026, 9, 30)  # 수요일
    assert main.is_trading_day(day) and main.is_trading_day(day)
    assert len(calls) == 1
    clock["t"] += main.TRADING_DAY_RETRY_SEC + 1
    main.is_trading_day(day)
    assert len(calls) == 2  # 실패는 30분 뒤 다시 조회 (예전엔 하루 종일 고정)
    main._trading_day_cache.clear()


def test_session_end_waits_for_inflight_tick():
    async def run():
        loop = asyncio.get_running_loop()

        class C:
            _inflight = loop.run_in_executor(None, time.sleep, 0.2)

        t0 = time.perf_counter()
        await main._wait_inflight([C()])
        return time.perf_counter() - t0

    assert asyncio.run(run()) >= 0.15


def test_daily_mode_retries_after_session_error(monkeypatch):
    calls = {"n": 0}

    async def flaky(stop_event):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("disk full")
        stop_event.set()
        return "stopped"

    async def no_sleep(stop_event, sec):
        return stop_event.is_set()

    monkeypatch.setattr(main, "run_session", flaky)
    monkeypatch.setattr(main, "_sleep_or_stop", no_sleep)
    monkeypatch.setattr(main.ka, "auth", lambda svr: True)
    BOT_STATE.reset()
    assert asyncio.run(main.run_bot(asyncio.Event(), daily=True)) == "stopped"
    assert calls["n"] == 2 and any("세션 오류" in e["message"] for e in BOT_STATE.snapshot()["events"])


def test_non_daily_mode_raises_session_error(monkeypatch):
    async def broken(stop_event):
        raise OSError("disk full")

    monkeypatch.setattr(main, "run_session", broken)
    monkeypatch.setattr(main.ka, "auth", lambda svr: True)
    with pytest.raises(OSError):
        asyncio.run(main.run_bot(asyncio.Event(), daily=False))


def test_settings_commission_fields():
    s = BotSettings.from_dict({"scalp_commission_pct": 0.005, "scalp_sell_tax_pct": 0.18})
    assert s.scalp_params().commission_pct == 0.005 and s.scalp_params().sell_tax_pct == 0.18
    with pytest.raises(SettingsError):
        BotSettings.from_dict({"scalp_commission_pct": 2})
    assert settings_mod.SCALP_FIELD_MAP["scalp_sell_tax_pct"] == "sell_tax_pct"
