"""
대시보드 컨트롤러(dashboard/controller.py)·실행 진입점(dashboard/__main__.py)·운영 흐름 통합 테스트

- 컨트롤러는 가짜 main.run_bot 코루틴과 가짜 data_fetcher/KillSwitch 로 돌린다(KIS 호출 없음).
- __main__ 은 uvicorn.run·load_dotenv 를 바꿔 서버를 띄우지 않고 실제 .env 도 읽지 않는다.
- 통합 흐름은 conftest 의 client 픽스처(임시 설정·LOG_DIR)로 돈다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from collections import namedtuple
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

import main
from dashboard import controller as ctl_mod
from dashboard.controller import BotController
from strategy_builder.core import data_fetcher
from strategy_builder.runtime import BOT_STATE, BotSettings
from strategy_builder.runtime import settings as settings_mod
from tests.conftest import dashboard_client

ROOT = Path(__file__).resolve().parents[1]
_MAIN_GLOBALS = ("WATCHLIST", "STRATEGY", "RSI_BUY_THRESHOLD", "MIN_ORDER_INTERVAL_SEC", "MAX_BUYS_PER_STOCK_PER_DAY",
                 "MAX_POSITION_PCT", "KILL_SWITCH_LOSS_RATE", "REVIEW_COOLDOWN_SEC", "SCALP_PARAMS",
                 "MAX_ORDER_AMOUNT", "PAIRS", "ENV_DV", "run_bot")


@pytest.fixture
def ctl(tmp_path, monkeypatch):
    """모의 계좌 BotController (설정 파일은 임시 폴더, main 전역·TRADE_REVIEWER 는 테스트 후 복원)"""
    for name in _MAIN_GLOBALS:
        monkeypatch.setattr(main, name, getattr(main, name))
    monkeypatch.setenv("TRADE_REVIEWER", "local")
    monkeypatch.setattr(settings_mod, "DEFAULT_PATH", tmp_path / "bot_settings.json")
    monkeypatch.setattr(main, "ENV_DV", "demo")
    BOT_STATE.reset()
    yield BotController(BotSettings())
    BOT_STATE.reset()


async def _wait_run_bot(stop_event, *, daily=False):
    BOT_STATE.set_status("running")
    await stop_event.wait()
    BOT_STATE.set_status("stopped")


def _events(kind: str | None = None) -> list[str]:
    return [e["message"] for e in BOT_STATE.snapshot()["events"] if kind is None or e["kind"] == kind]


# =============================================================================
# 시작 / 정지
# =============================================================================

def test_start_twice_raises_and_stop_when_not_running_is_noop(ctl, monkeypatch):
    monkeypatch.setattr(main, "run_bot", _wait_run_bot)

    async def scenario():
        await ctl.stop()  # 실행 중 아님 → 아무 것도 안 함
        assert "대시보드에서 봇 정지 요청" not in _events()
        await ctl.start()
        await asyncio.sleep(0)
        assert ctl.running
        with pytest.raises(RuntimeError, match="이미 실행 중"):
            await ctl.start()
        await ctl.stop(timeout=1)
        assert not ctl.running and BOT_STATE.status == "stopped"

    asyncio.run(scenario())
    assert _events("system")[:2] == ["대시보드에서 봇 정지 요청", "대시보드에서 봇 시작"]


def test_start_reapplies_settings(ctl, monkeypatch):
    monkeypatch.setattr(main, "run_bot", _wait_run_bot)
    ctl.settings = BotSettings.from_dict({"rsi_buy_threshold": 22})

    async def scenario():
        await ctl.start()
        assert main.RSI_BUY_THRESHOLD == 22
        await ctl.stop(timeout=1)

    asyncio.run(scenario())


def test_stop_timeout_cancels_task(ctl, monkeypatch):
    async def stubborn(stop_event, *, daily=False):
        await asyncio.sleep(3600)  # stop_event 무시

    monkeypatch.setattr(main, "run_bot", stubborn)

    async def scenario():
        await ctl.start()
        await asyncio.sleep(0)
        await ctl.stop(timeout=0.05)
        assert not ctl.running

    asyncio.run(scenario())
    snap = BOT_STATE.snapshot()
    assert snap["status"] == "stopped" and "봇 정지 실패" not in " ".join(_events())


@pytest.mark.parametrize("second", [asyncio.TimeoutError, ValueError])
def test_stop_task_that_never_finishes_reports_error(ctl, monkeypatch, caplog, second):
    """취소 후에도 끝나지 않으면(또는 취소 대기 중 다른 예외) 오류 이벤트를 남긴다"""
    monkeypatch.setattr(main, "run_bot", _wait_run_bot)
    real_wait_for = asyncio.wait_for
    calls = []

    async def fake_wait_for(aw, timeout):
        calls.append(timeout)
        if isinstance(aw, asyncio.Future) and not isinstance(aw, asyncio.Task):
            aw.cancel()  # shield 래퍼 정리
        if len(calls) == 1:
            raise asyncio.TimeoutError
        raise second("still running")

    async def scenario():
        await ctl.start()
        await asyncio.sleep(0)
        task = ctl._task
        # 첫 cancel 을 무시하는 태스크처럼: cancel 을 가로채 아무 것도 하지 않게
        monkeypatch.setattr(task, "cancel", lambda *a, **k: False)
        monkeypatch.setattr(asyncio, "wait_for", fake_wait_for)
        with caplog.at_level(logging.ERROR, logger="dashboard"):
            await ctl.stop(timeout=0.01)
        monkeypatch.setattr(asyncio, "wait_for", real_wait_for)
        assert ctl.running  # 아직 안 끝남
        ctl._stop_event.set()
        await real_wait_for(task, 1)

    asyncio.run(scenario())
    assert calls == [0.01, 5]
    assert "봇 정지 실패: 작업이 끝나지 않음 (계좌 확인 필요)" in _events("error")
    assert "취소 후에도 끝나지 않았습니다" in caplog.text
    if second is ValueError:
        assert "봇 취소 중 오류" in caplog.text


def test_run_system_exit_sets_error(ctl, monkeypatch):
    async def exits(stop_event, *, daily=False):
        raise SystemExit("토큰 발급 실패")

    monkeypatch.setattr(main, "run_bot", exits)

    async def scenario():
        await ctl.start()
        await ctl._task

    asyncio.run(scenario())
    snap = BOT_STATE.snapshot()
    assert snap["status"] == "error" and "토큰 발급 실패" in _events("error")


def test_run_generic_exception_sets_error(ctl, monkeypatch):
    async def boom(stop_event, *, daily=False):
        raise KeyError("x")

    monkeypatch.setattr(main, "run_bot", boom)

    async def scenario():
        await ctl.start()
        await ctl._task
        assert not ctl.running

    asyncio.run(scenario())
    assert BOT_STATE.snapshot()["status"] == "error"
    assert any(m.startswith("봇 실행 오류:") for m in _events("error"))


# =============================================================================
# 설정
# =============================================================================

def test_update_settings_restart_detection(ctl, monkeypatch, tmp_path):
    monkeypatch.setattr(main, "run_bot", _wait_run_bot)
    assert ctl.update_settings(BotSettings.from_dict({"watchlist": {"229200": "KODEX 코스닥150"}})) is False
    assert (tmp_path / "bot_settings.json").is_file() and main.WATCHLIST == {"229200": "KODEX 코스닥150"}

    async def scenario():
        await ctl.start()
        await asyncio.sleep(0)
        r1 = ctl.update_settings(BotSettings.from_dict({"watchlist": {"229200": "KODEX 코스닥150"},
                                                        "rsi_buy_threshold": 28}))
        r2 = ctl.update_settings(BotSettings.from_dict({"watchlist": {"229200": "KODEX 코스닥150"},
                                                        "rsi_buy_threshold": 28, "trade_reviewer": "off"}))
        await ctl.stop(timeout=1)
        return r1, r2

    assert asyncio.run(scenario()) == (False, True)
    assert main.RSI_BUY_THRESHOLD == 28 and os.environ["TRADE_REVIEWER"] == "off"
    events = _events("system")
    assert "설정 변경: rsi_buy_threshold 30.0→28.0" in events
    assert any(m.startswith("설정 변경 (재시작 후 적용 항목 있음): trade_reviewer ") and m.endswith("→'off'")
               for m in events)


def test_update_settings_event_lists_changes(ctl, caplog):
    base = ctl.settings
    many = BotSettings.from_dict({**base.to_dict(), "scalp_stop_loss_pct": 0.3, "scalp_take_profit_pct": 0.9,
                                  "scalp_trailing_pct": 0.3, "scalp_cooldown_sec": 99, "scalp_max_hold_sec": 999,
                                  "scalp_max_trades_per_day": 7, "daily_loss_limit": 5000})
    with caplog.at_level("INFO", logger="dashboard"):
        ctl.update_settings(many)
        ctl.update_settings(many)
    second, first = _events("system")[:2]  # 최근 것부터
    assert first.startswith("설정 변경: scalp_take_profit_pct ") and first.endswith(" 외 2개")  # 이벤트는 5개까지
    assert "daily_loss_limit 0→5000" in caplog.text  # 로그에는 전부
    assert second == "설정 변경: 바뀐 항목 없음"


# =============================================================================
# 인증 / 계좌 / 후보 시세
# =============================================================================

Env = namedtuple("Env", ["my_url"])


def _auth_patch(monkeypatch, ok: bool = True, delay: float = 0.0):
    state = {"trenv": Env(None), "calls": []}

    def auth(svr):
        state["calls"].append(svr)
        time.sleep(delay)  # 워커 스레드 - 다른 요청이 락에서 기다리게
        if ok:
            state["trenv"] = Env("https://fake")
        return ok

    monkeypatch.setattr(ctl_mod.ka, "getTREnv", lambda: state["trenv"])
    monkeypatch.setattr(ctl_mod.ka, "auth", auth)
    return state


def test_ensure_auth_skips_when_authenticated(ctl, monkeypatch):
    monkeypatch.setattr(ctl_mod.ka, "getTREnv", lambda: Env("https://fake"))
    monkeypatch.setattr(ctl_mod.ka, "auth", lambda svr: pytest.fail("auth called"))
    asyncio.run(ctl._ensure_auth())


def test_ensure_auth_once_under_concurrency(ctl, monkeypatch):
    st = _auth_patch(monkeypatch, delay=0.05)

    async def scenario():
        await asyncio.gather(ctl._ensure_auth(), ctl._ensure_auth(), ctl._ensure_auth())
        await ctl._ensure_auth()

    asyncio.run(scenario())
    assert st["calls"] == ["vps"]  # 모의 → vps, 한 번만


def test_ensure_auth_failure(ctl, monkeypatch):
    _auth_patch(monkeypatch, ok=False)
    with pytest.raises(RuntimeError, match="KIS 인증 실패"):
        asyncio.run(ctl._ensure_auth())


def _patch_account(monkeypatch, *, deposit=None, holdings="default", pending=None):
    calls = {"n": 0}

    def get_deposit(env):
        calls["n"] += 1
        return {"deposit": 1_000, "total_eval": 2_000} if deposit is None else deposit

    hold = pd.DataFrame([{"code": "069500", "qty": 1}]) if isinstance(holdings, str) else holdings
    monkeypatch.setattr(data_fetcher, "get_deposit", get_deposit)
    monkeypatch.setattr(data_fetcher, "get_holdings_checked", lambda env: hold)
    monkeypatch.setattr(data_fetcher, "get_pending_orders",
                        lambda env: (pd.DataFrame([{"order_no": "1"}]) if pending else pd.DataFrame(), bool(pending)))
    return calls


def test_account_cache_and_force(ctl, monkeypatch):
    calls = _patch_account(monkeypatch, pending=True)

    async def scenario():
        a = await ctl.account()
        b = await ctl.account()
        c = await ctl.account(force=True)
        return a, b, c

    a, b, c = asyncio.run(scenario())
    assert calls["n"] == 2 and a is b and c is not a
    assert a["holdings"] == [{"code": "069500", "qty": 1}] and a["pending"] == [{"order_no": "1"}]
    assert a["pending_ok"] is True and a["fetched_at"]


def test_account_cache_expires(ctl, monkeypatch):
    calls = _patch_account(monkeypatch, holdings=pd.DataFrame())
    t = [1000.0]
    monkeypatch.setattr(ctl_mod.time, "monotonic", lambda: t[0])

    async def scenario():
        first = await ctl.account()
        t[0] += ctl_mod.ACCOUNT_CACHE_SEC + 1
        await ctl.account()
        return first

    first = asyncio.run(scenario())
    assert calls["n"] == 2 and first["holdings"] == [] and first["pending"] == [] and first["pending_ok"] is False


@pytest.mark.parametrize("kw", [{"deposit": {}}, {"holdings": None}])
def test_account_failure_raises_and_is_not_cached(ctl, monkeypatch, kw):
    _patch_account(monkeypatch, **kw)
    with pytest.raises(RuntimeError, match="계좌 조회 실패"):
        asyncio.run(ctl.account())
    assert ctl._account_cache is None


def test_account_auth_failure(ctl, monkeypatch):
    _auth_patch(monkeypatch, ok=False)
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: pytest.fail("조회하면 안 됨"))
    with pytest.raises(RuntimeError, match="KIS 인증 실패"):
        asyncio.run(ctl.account())


def test_universe_quotes_partial_failures_cache_and_force(ctl, monkeypatch):
    from strategy_builder.runtime.universe import catalog_codes
    codes = catalog_codes()
    calls = []

    def price(code, env):
        calls.append(code)
        if code == codes[0]:
            return {}  # 실패한 종목은 빠진다
        return {"price": 100, "change_rate": 0.5, "trade_value": 10, "volume": 1, "extra": "x"}

    monkeypatch.setattr(data_fetcher, "get_current_price", price)

    async def scenario():
        a = await ctl.universe_quotes()
        b = await ctl.universe_quotes()
        c = await ctl.universe_quotes(force=True)
        return a, b, c

    a, b, c = asyncio.run(scenario())
    assert codes[0] not in a["quotes"] and len(a["quotes"]) == len(codes) - 1
    assert a["quotes"][codes[1]] == {"price": 100, "change_rate": 0.5, "trade_value": 10, "volume": 1}
    assert a is b and c is not a and len(calls) == 2 * len(codes)


def test_universe_quotes_all_failed_not_cached(ctl, monkeypatch):
    n = []
    monkeypatch.setattr(data_fetcher, "get_current_price", lambda code, env: n.append(code) or {})

    async def scenario():
        a = await ctl.universe_quotes()
        await ctl.universe_quotes()
        return a

    a = asyncio.run(scenario())
    assert a["quotes"] == {} and ctl._quotes_cache is None
    from strategy_builder.runtime.universe import catalog_codes
    assert len(n) == 2 * len(catalog_codes())


def test_universe_quotes_auth_failure(ctl, monkeypatch):
    _auth_patch(monkeypatch, ok=False)
    with pytest.raises(RuntimeError, match="KIS 인증 실패"):
        asyncio.run(ctl.universe_quotes())


# =============================================================================
# 수동 킬 스위치
# =============================================================================

class _FakeKS:
    def __init__(self, result=True):
        self.result, self.reasons = result, []

    def trigger_manual(self, reason):
        self.reasons.append(reason)
        return self.result


def test_manual_kill_switch_uses_active_session(ctl, monkeypatch):
    ks = _FakeKS(result=False)
    monkeypatch.setattr(main, "get_active_kill_switch", lambda: ks)
    monkeypatch.setattr(main, "KillSwitch", lambda ex: pytest.fail("세션 킬 스위치를 써야 함"))
    ctl._account_cache = (0.0, {"deposit": {}})
    assert asyncio.run(ctl.manual_kill_switch()) == "already_triggered"
    assert ks.reasons == ["대시보드 수동 발동"] and ctl._account_cache is None


def test_manual_kill_switch_without_session_builds_one_shot(ctl, monkeypatch):
    made = {}
    ks = _FakeKS(result=True)
    monkeypatch.setattr(main, "get_active_kill_switch", lambda: None)

    def make_exec(env_dv):
        made["env"] = env_dv
        return "EXEC"

    def make_ks(ex):
        made["ex"] = ex
        return ks

    monkeypatch.setattr(main, "OrderExecutor", make_exec)
    monkeypatch.setattr(main, "KillSwitch", make_ks)
    assert asyncio.run(ctl.manual_kill_switch()) == "triggered"
    assert made == {"env": "demo", "ex": "EXEC"} and ks.reasons == ["대시보드 수동 발동"]


def test_manual_kill_switch_without_session_auth_failure(ctl, monkeypatch):
    monkeypatch.setattr(main, "get_active_kill_switch", lambda: None)
    _auth_patch(monkeypatch, ok=False)
    with pytest.raises(RuntimeError, match="KIS 인증 실패"):
        asyncio.run(ctl.manual_kill_switch())


def test_controller_properties(ctl, monkeypatch):
    assert ctl.env_dv == "demo" and ctl.is_real is False and ctl.running is False
    monkeypatch.setattr(main, "ENV_DV", "real")
    assert ctl.is_real is True


# =============================================================================
# dashboard/__main__.py
# =============================================================================

_DASH_CALLS: dict = {}  # dash_main 이 가짜 uvicorn.run·basicConfig 에 넘어온 인자를 모아 둔다


@pytest.fixture
def dash_main(monkeypatch, tmp_path):
    """dashboard.__main__ 을 불러오되 .env·uvicorn·basicConfig 는 가짜로. 환경변수·cwd 는 테스트 후 복원"""
    import dotenv
    import uvicorn

    cwd = os.getcwd()
    saved = dict(os.environ)
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)
    logging_cfg = {}
    monkeypatch.setattr(logging, "basicConfig", lambda **k: logging_cfg.update(k))
    ran = {}
    opts = {}

    def fake_run(app, host, port, **kw):
        ran.update(app=app, host=host, port=port)
        opts.update(kw)

    monkeypatch.setattr(uvicorn, "run", fake_run)
    _DASH_CALLS.clear()
    _DASH_CALLS.update(uvicorn=opts, logging=logging_cfg)  # 접근 로그·콘솔 레벨 (test_dashboard_main_console_is_quiet)
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "kis_devlp.yaml").write_text("my_app: x\n", encoding="utf-8")
    monkeypatch.setenv("KIS_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("KIS_ENV", "demo")
    import dashboard.__main__ as dm
    yield dm, ran
    os.environ.clear()
    os.environ.update(saved)
    os.chdir(cwd)


def test_dashboard_main_console_is_quiet(dash_main, monkeypatch, capsys):
    """run_dashboard.bat 이 콘솔 출력을 dashboard.log 에 쌓으므로, 2초 폴링 접근 로그와 INFO 는 콘솔로 내보내지 않는다
    (JSONL 로그 파일·화면 로그 버퍼는 루트 레벨 INFO 로 그대로 받는다)."""
    dm, ran = dash_main
    _run_dm(monkeypatch, dm, "--env", "demo")
    assert _DASH_CALLS["uvicorn"].get("access_log") is False
    log_cfg = _DASH_CALLS["logging"]
    assert log_cfg["level"] == logging.INFO
    (console,) = log_cfg["handlers"]
    assert console.level == logging.WARNING
    monkeypatch.setenv("CONSOLE_LOG_LEVEL", "INFO")  # 문제 조사 때는 .env 로 다시 자세히
    _run_dm(monkeypatch, dm, "--env", "demo")
    assert _DASH_CALLS["logging"]["handlers"][0].level == logging.INFO
    capsys.readouterr()


def _run_dm(monkeypatch, dm, *args):
    monkeypatch.setattr(sys, "argv", ["dashboard", *args])
    dm.main()


@pytest.mark.parametrize("args, env, port", [
    ([], "demo", 8100),
    (["--env", "real"], "real", 8101),
    (["--env", "demo"], "demo", 8100),
])
def test_dashboard_main_default_ports(dash_main, monkeypatch, capsys, args, env, port):
    dm, ran = dash_main
    _run_dm(monkeypatch, dm, *args)
    assert ran == {"app": "dashboard.app:app", "host": "127.0.0.1", "port": port}
    assert os.environ["KIS_ENV"] == env
    assert f"http://127.0.0.1:{port}" in capsys.readouterr().out


def test_dashboard_main_port_override_sets_env(dash_main, monkeypatch, capsys):
    dm, ran = dash_main
    _run_dm(monkeypatch, dm, "--env", "real", "--port", "9123")
    assert ran["port"] == 9123 and os.environ["DASHBOARD_PORT_REAL"] == "9123"
    assert "DASHBOARD_PORT_DEMO" not in os.environ
    capsys.readouterr()


def test_dashboard_main_kis_env_from_environment(dash_main, monkeypatch, capsys):
    dm, ran = dash_main
    monkeypatch.setenv("KIS_ENV", "prod")
    _run_dm(monkeypatch, dm)
    assert os.environ["KIS_ENV"] == "real" and ran["port"] == 8101
    capsys.readouterr()


def test_dashboard_main_missing_config_exits(dash_main, monkeypatch, tmp_path):
    dm, ran = dash_main
    empty = tmp_path / "nocfg"
    empty.mkdir()
    monkeypatch.setenv("KIS_CONFIG_DIR", str(empty))
    with pytest.raises(SystemExit) as e:
        _run_dm(monkeypatch, dm, "--env", "demo")
    assert "KIS 설정 파일이 없습니다" in str(e.value.code) and str(empty / "kis_devlp.yaml") in str(e.value.code)
    assert ran == {}


def test_dashboard_main_external_host_requires_token(dash_main, monkeypatch, capsys):
    dm, ran = dash_main
    monkeypatch.setenv("DASHBOARD_HOST", "0.0.0.0")
    with pytest.raises(SystemExit, match="DASHBOARD_TOKEN"):
        _run_dm(monkeypatch, dm)
    assert ran == {}
    monkeypatch.setenv("DASHBOARD_TOKEN", "t")
    _run_dm(monkeypatch, dm)
    assert ran["host"] == "0.0.0.0"
    capsys.readouterr()


def test_dashboard_main_localhost_needs_no_token(dash_main, monkeypatch, capsys):
    dm, ran = dash_main
    monkeypatch.setenv("DASHBOARD_HOST", "localhost")
    _run_dm(monkeypatch, dm)
    assert ran["host"] == "localhost"
    capsys.readouterr()


def test_dashboard_main_bad_env_is_argparse_error(dash_main, monkeypatch, capsys):
    dm, ran = dash_main
    with pytest.raises(SystemExit) as e:
        _run_dm(monkeypatch, dm, "--env", "prod")
    assert e.value.code == 2 and ran == {}
    capsys.readouterr()


# =============================================================================
# app.py 남은 분기
# =============================================================================

@pytest.fixture
def lifespan_client(tmp_path, monkeypatch):
    """lifespan 전에 환경을 정할 수 있는 TestClient 팩토리 (client 픽스처와 같은 격리)"""
    for name in _MAIN_GLOBALS:
        monkeypatch.setattr(main, name, getattr(main, name))
    monkeypatch.setenv("TRADE_REVIEWER", "local")
    monkeypatch.setattr(settings_mod, "DEFAULT_PATH", tmp_path / "bot_settings.json")
    monkeypatch.setattr(main, "REVIEW_LOG_PATH", str(tmp_path / "reviews.jsonl"))
    BOT_STATE.reset()
    from dashboard.app import app

    yield lambda: dashboard_client(app)
    BOT_STATE.reset()


def test_auto_start_in_demo(lifespan_client, monkeypatch):
    monkeypatch.setattr(main, "ENV_DV", "demo")
    monkeypatch.setattr(main, "run_bot", _wait_run_bot)
    monkeypatch.setenv("AUTO_START_BOT", "1")
    with lifespan_client() as c:
        assert c.get("/api/status").json()["running"] is True
    assert BOT_STATE.status == "stopped"  # 종료 시 정지


def test_auto_start_ignored_in_real(lifespan_client, monkeypatch, caplog):
    monkeypatch.setattr(main, "ENV_DV", "real")
    monkeypatch.setattr(main, "run_bot", lambda *a, **k: pytest.fail("실전 자동 시작 금지"))
    monkeypatch.setenv("AUTO_START_BOT", "1")
    with caplog.at_level(logging.WARNING, logger="dashboard"), lifespan_client() as c:
        assert c.get("/api/status").json()["running"] is False
    assert "AUTO_START_BOT 은 실전 모드에서 무시됩니다" in caplog.text


def test_peer_url_override_and_open_bind(client, monkeypatch):
    monkeypatch.setenv("DASHBOARD_PEER_URL", "http://peer.example:9000/")
    assert client.get("/api/status").json()["peer_url"] == "http://peer.example:9000"
    monkeypatch.setenv("DASHBOARD_HOST", "0.0.0.0")
    assert client.get("/api/status", headers={"host": "anything.example"}).status_code == 200  # 검사 안 함
    monkeypatch.setenv("DASHBOARD_HOST", "127.0.0.1")
    assert client.get("/api/status", headers={"host": "evil.example"}).status_code == 403


def test_kill_switch_api_503_and_already_triggered(client, monkeypatch):
    c = client.app.state.controller

    async def fail():
        raise RuntimeError("KIS 인증 실패")

    monkeypatch.setattr(c, "manual_kill_switch", fail)
    r = client.post("/api/kill-switch", json={"confirm": "전량매도"})
    assert r.status_code == 503 and r.json()["detail"] == "KIS 인증 실패"

    async def already():
        return "already_triggered"

    monkeypatch.setattr(c, "manual_kill_switch", already)
    r = client.post("/api/kill-switch", json={"confirm": "전량매도"})
    assert r.status_code == 200 and r.json()["ok"] is False


def test_universe_quotes_api_503(client, monkeypatch):
    monkeypatch.setattr(ctl_mod.ka, "getTREnv", lambda: Env(None))
    monkeypatch.setattr(ctl_mod.ka, "auth", lambda svr: False)
    r = client.get("/api/universe/quotes")
    assert r.status_code == 503 and "KIS 인증 실패" in r.json()["detail"]


def test_reviews_relative_path_and_missing_file(client, monkeypatch):
    rel = "tests/__no_such_reviews__.jsonl"
    assert not (ROOT / rel).exists()
    monkeypatch.setattr(main, "REVIEW_LOG_PATH", rel)
    r = client.get("/api/reviews")
    assert r.status_code == 200 and r.json()["items"] == []
    assert not (ROOT / rel).exists()


def test_log_report_write_failure_is_500(client, monkeypatch):
    import dashboard.app as app_mod

    def fail(*a, **k):
        raise PermissionError("locked")

    monkeypatch.setattr(app_mod, "write_report_text", fail)
    r = client.post("/api/log-report")
    assert r.status_code == 500 and "locked" in r.json()["detail"]


def test_log_report_download_is_what_this_request_wrote(client, monkeypatch):
    # 2026-11-20 검증: 저장 파일을 다시 읽어 돌려주면 그사이 다른 저장(세션 종료 보고서·analyze_logs)이 덮어쓴 내용이나 쓰는 중인
    # 파일(한글 가운데서 끊기면 UnicodeDecodeError → 500)을 내려받는다 - 이 요청이 쓴 본문을 그대로 돌려준다
    import dashboard.app as app_mod

    real = app_mod.write_report_text

    def then_rewritten(*a, **k):
        path, text = real(*a, **k)
        path.write_bytes("# 다른 저장".encode("utf-8")[:-1])  # 다른 저장이 쓰는 중 (한글 가운데서 끊김)
        return path, text

    monkeypatch.setattr(app_mod, "write_report_text", then_rewritten)
    r = client.post("/api/log-report")
    assert r.status_code == 200 and r.json()["markdown"].startswith("# 봇 로그 분석 보고서")


def test_log_report_download_has_day_sections_like_saved_file(client):
    # 2026-11-20 코드 리뷰: 내려받는 보고서(응답 마크다운)에는 자산배분·오버나잇 절이 없었다 - 같은 이름으로 저장한 파일에는 있는데
    log_dir = Path(os.environ["LOG_DIR"])
    log_dir.mkdir(parents=True, exist_ok=True)
    today = date.today().isoformat()
    (log_dir / f"alloc-{today}.jsonl").write_text(json.dumps(
        {"kind": "result", "status": "none", "budget": 1, "equity": 1, "held": {}, "target": {}}) + "\n", encoding="utf-8")
    (log_dir / f"overnight-{today}.jsonl").write_text(json.dumps(
        {"kind": "result", "side": "SELL", "status": "none"}) + "\n", encoding="utf-8")
    md = client.post("/api/log-report").json()["markdown"]
    saved = (log_dir / "reports" / f"report-{today}.md").read_text(encoding="utf-8")
    assert md.count("## 자산배분") == 1 and md.count("## 오버나잇") == 1
    assert md[md.index("## 자산배분"):] == saved[saved.index("## 자산배분"):]  # 끝 절도 저장한 파일 그대로


# =============================================================================
# 운영 흐름 통합
# =============================================================================

def test_operator_flow(client, monkeypatch, tmp_path):
    """상태 확인 → 프리셋·후보에서 설정 저장 → 계좌·시세 → 시작 → 실행 확인 → 정지 → 로그 요약·보고서"""
    monkeypatch.setattr(main, "run_bot", _wait_run_bot)
    _patch_account(monkeypatch)
    monkeypatch.setattr(data_fetcher, "get_current_price",
                        lambda code, env: {"price": 10_000, "change_rate": 0.1, "trade_value": 5, "volume": 1})
    log_dir = Path(os.environ["LOG_DIR"])
    assert log_dir.is_relative_to(tmp_path)
    today = date.today().isoformat()
    log_dir.mkdir(parents=True, exist_ok=True)
    with (log_dir / f"errors-{today}.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": f"{today}T10:00:00", "level": "ERROR", "logger": "main",
                            "msg": "KIS 요청 실패 테스트", "where": "main.f:1"}, ensure_ascii=False) + "\n")

    s = client.get("/api/status").json()
    assert s["running"] is False and s["profile"] == "demo"
    settings = s["settings"]

    presets = client.get("/api/presets").json()
    pr = next(p for p in presets["presets"] if p["key"] == "balanced")
    items = client.get("/api/universe").json()["items"]
    watch = {it["code"]: it["name"] for it in items[:2]}
    body = {**settings, **pr["values"], "watchlist": watch, "pairs": {}}
    r = client.put("/api/settings", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["restart_required"] is False and r.json()["settings"]["watchlist"] == watch
    assert client.get("/api/presets").json()["current"] == "balanced"
    assert main.WATCHLIST == watch

    acct = client.get("/api/account").json()
    assert acct["deposit"]["deposit"] == 1_000 and acct["holdings"]
    q = client.get("/api/universe/quotes").json()
    assert len(q["quotes"]) == len(items)

    assert client.post("/api/bot/start", json={}).json()["ok"] is True
    st = client.get("/api/status").json()
    assert st["running"] is True and st["bot"]["status"] == "running"
    assert client.get("/api/health").json()["running"] is True
    # 운영 중 관심종목 변경 → 재시작 필요
    r = client.put("/api/settings", json={**body, "watchlist": {items[0]["code"]: items[0]["name"]}})
    assert r.json()["restart_required"] is True

    assert client.post("/api/bot/stop").json()["message"] == "봇을 정지했습니다"
    assert client.post("/api/bot/stop").json()["message"] == "이미 정지 상태입니다"
    st = client.get("/api/status").json()
    assert st["running"] is False and st["bot"]["status"] == "stopped"
    msgs = [e["message"] for e in st["bot"]["events"]]
    assert "대시보드에서 봇 시작" in msgs and "대시보드에서 봇 정지 요청" in msgs

    summ = client.get("/api/log-summary", params={"days": 500}).json()
    # 응답의 경로는 홈을 ~ 로 줄여 온다 (사용자 이름을 싣지 않음) - 펼치면 실제 경로
    assert Path(summ["log_dir"]).expanduser() == log_dir and summ["error_groups_total"] >= 1
    rep = client.post("/api/log-report", params={"days": 0}).json()
    assert Path(rep["path"]).expanduser().parent == log_dir / "reports" and Path(rep["path"]).expanduser().is_file()
    assert rep["markdown"].startswith("#")
