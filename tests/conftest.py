"""
pytest 공통 설정

kis_auth 는 import 시점에 config/kis_devlp.yaml 을 읽고 토큰 파일을 만드는 부작용이
있으므로, 테스트에서는 가짜 kis_auth 모듈을 sys.modules 에 먼저 등록해 네트워크/파일
접근 없이 strategy_builder 와 main 을 import 할 수 있게 한다.
"""

import itertools
import sys
import types
from collections import namedtuple
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


KISEnv = namedtuple(
    "KISEnv",
    ["my_app", "my_sec", "my_acct", "my_prod", "my_htsid", "my_token", "my_url", "my_url_ws"],
)


class FakeBody:
    def __init__(self, **fields):
        self.__dict__.update(fields)

    def __getattr__(self, name):
        return None


class FakeResp:
    """kis_auth.APIResp 의 최소 인터페이스"""

    def __init__(self, ok=True, msg_cd="0", msg1="", header=None, **body):
        self._ok = ok
        self._body = FakeBody(rt_cd="0" if ok else "1", msg_cd=msg_cd, msg1=msg1, **body)
        self._header = FakeBody(**(header or {}))  # 응답 헤더 (tr_cont 등, 없는 이름은 None)

    def isOK(self):
        return self._ok

    def getBody(self):
        return self._body

    def getHeader(self):
        return self._header

    def getErrorCode(self):
        return self._body.msg_cd

    def getErrorMessage(self):
        return self._body.msg1

    def printError(self, url=""):
        pass


def _make_fake_kis_auth() -> types.ModuleType:
    mod = types.ModuleType("kis_auth")
    state = {
        "trenv": KISEnv(
            my_app="app", my_sec="sec", my_acct="12345678", my_prod="01", my_htsid="id",
            my_token="tok", my_url="https://fake", my_url_ws="ws://fake",
        ),
        "paper": True,
        "calls": [],
        "responder": None,
    }

    def auth(svr="prod", product="01", url=None):
        state["paper"] = svr == "vps"
        return True

    def auth_failure():
        return state.get("auth_failure")

    def getTREnv():
        return state["trenv"]

    def isPaperTrading():
        return state["paper"]

    def _url_fetch(api_url, ptr_id, tr_cont, params, appendHeaders=None, postFlag=False, hashFlag=True,
                   rate_retries=None, rate_backoff=1.0):
        call = {"url": api_url, "tr_id": ptr_id, "tr_cont": tr_cont, "params": dict(params), "post": postFlag}
        if rate_retries is not None:  # 호가 폴링처럼 재시도를 줄인 호출만 남긴다 (기존 호출 비교는 그대로)
            call["rate"] = (rate_retries, rate_backoff)
        state["calls"].append(call)
        responder = state["responder"]
        if responder is None:
            return FakeResp(ok=False, msg_cd="TEST", msg1="no responder configured")
        return responder(api_url, ptr_id, params)

    def net_status():
        return {"down": False, "since": None, "cause": None, "fails": 0, "last_error": ""}

    mod.auth = auth
    mod.auth_failure = auth_failure
    mod.getTREnv = getTREnv
    mod.isPaperTrading = isPaperTrading
    mod._url_fetch = _url_fetch
    mod.net_status = net_status
    mod._state = state
    mod.FakeResp = FakeResp
    return mod


_fake_kis_auth = _make_fake_kis_auth()
sys.modules.setdefault("kis_auth", _fake_kis_auth)


@pytest.fixture
def fake_ka():
    """가짜 kis_auth 모듈. 테스트마다 호출 기록/응답기를 초기화한다."""
    _fake_kis_auth._state["calls"].clear()
    _fake_kis_auth._state["responder"] = None
    yield _fake_kis_auth
    _fake_kis_auth._state["responder"] = None


_LOG_SEQ = itertools.count()


@pytest.fixture(scope="session")
def _log_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """LOG_DIR 격리용 세션 공용 임시 폴더 (테스트마다 tmp_path 를 만들면 Windows 에서 수십 ms 씩 든다)"""
    return tmp_path_factory.mktemp("logs")


@pytest.fixture(autouse=True)
def _isolated_log_dir(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, _log_root: Path):
    """테스트가 실제 logs/ 폴더에 쓰지 않도록 LOG_DIR 을 임시 폴더로 돌리고, 설치된 파일 핸들러를 해제한다.

    tmp_path 를 쓰는 테스트는 tmp_path/logs (테스트가 그 경로를 기대함), 나머지는 세션 폴더 아래 테스트별
    하위 경로(쓰기 전까지는 만들지 않음)를 쓴다.
    """
    if "tmp_path" in request.fixturenames:
        log_dir = request.getfixturevalue("tmp_path") / "logs"
    else:
        log_dir = _log_root / f"t{next(_LOG_SEQ)}"
    monkeypatch.setenv("LOG_DIR", str(log_dir))
    # 봇 포지션 저장 파일도 실제 config/ 가 아니라 테스트별 경로로 (세션을 돌리는 테스트가 실제 파일을 덮지 않게)
    monkeypatch.setenv("BOT_POSITIONS_PATH", str(log_dir / "bot_positions.json"))
    monkeypatch.setenv("ALLOC_STATE_PATH", str(log_dir / "alloc_state.json"))  # 자산배분 낙폭 고점·정지 상태
    monkeypatch.setenv("OVERNIGHT_STATE_PATH", str(log_dir / "overnight_state.json"))  # 오버나잇 보유 기록·누적 손익
    # 뉴스 스탠스 파일·'오늘 끄기' 상태·이력 폴더도 실제 config/·logs/ 가 아니라 테스트별 경로로
    monkeypatch.setenv("NEWS_STANCE_PATH", str(log_dir / "news_stance.json"))
    monkeypatch.setenv("NEWS_OVERRIDE_PATH", str(log_dir / "news_override.json"))
    monkeypatch.setenv("NEWS_LOG_DIR", str(log_dir / "news"))
    yield
    from strategy_builder.runtime.logfiles import teardown_file_logging
    teardown_file_logging()


# BotSettings.apply() 가 바꾸는 main 전역 - apply 를 직접 부르거나 대시보드로 설정을 저장하는 테스트가
# 다음 테스트에 값을 남기지 않게 테스트마다 되돌린다 (순서에 따라 다른 테스트가 실패하던 문제)
_MAIN_SETTING_GLOBALS = (
    "WATCHLIST", "STRATEGY", "RSI_BUY_THRESHOLD", "MIN_ORDER_INTERVAL_SEC", "MAX_BUYS_PER_STOCK_PER_DAY",
    "MAX_POSITION_PCT", "KILL_SWITCH_LOSS_RATE", "REVIEW_COOLDOWN_SEC", "SCALP_PARAMS", "MAX_ORDER_AMOUNT",
    "PAIRS", "DAILY_LOSS_LIMIT", "SHADOW_ENABLED", "REGIME_REF", "ALLOC_PARAMS", "ALLOC_LIMITS",
    "NEWS_ENABLED", "NEWS_LIMITS", "OVERNIGHT_ENABLED", "OVERNIGHT_LIMITS",
    # 세션 루프가 바꾸는 뉴스 스탠스 보기·다음 확인 시각 (_poll_news) - 앞 테스트의 보기·60초 간격이 남지 않게
    "_news_view", "_news_next_poll",
)


@pytest.fixture(autouse=True)
def _restore_main_settings():
    """테스트가 끝나면 설정으로 바뀌는 main 전역을 테스트 전 값으로 되돌린다 (main 을 import 한 뒤에만)."""
    main = sys.modules.get("main")
    saved = {k: getattr(main, k) for k in _MAIN_SETTING_GLOBALS if hasattr(main, k)} if main is not None else {}
    yield
    for k, v in saved.items():
        setattr(main, k, v)


@pytest.fixture(autouse=True)
def _no_order_verify_delay(monkeypatch):
    """주문 실패 후 잔고 확인 대기(1초)·잔고 API 호출 간격·장 시작 직후 시세 안정 대기를 테스트에서는 생략

    시세 안정 대기는 실제 시계 기준이라, 끄지 않으면 09:00~09:01 에 돈 세션 테스트만 최대 1분 늦어진다.
    """
    main = sys.modules.get("main")
    if main is not None:
        monkeypatch.setattr(main, "ORDER_VERIFY_DELAY_SEC", 0)
        monkeypatch.setattr(main, "OPEN_SETTLE_SEC", 0)
        if hasattr(main, "HOLDINGS_SYNC_RETRY_SEC"):  # 세션 시작 잔고 대조 재시도 간격
            monkeypatch.setattr(main, "HOLDINGS_SYNC_RETRY_SEC", 0)
        if hasattr(main, "KILL_SELL_RETRY_SEC"):  # 킬 스위치 매도·잔고 재시도 간격
            monkeypatch.setattr(main, "KILL_SELL_RETRY_SEC", 0)
    # 잔고 API 호출 간격(1초)도 생략 - 간격을 검사하는 테스트는 직접 다시 켠다
    from strategy_builder.core import data_fetcher
    monkeypatch.setattr(data_fetcher, "_BALANCE_MIN_INTERVAL_SEC", 0.0)


@pytest.fixture(autouse=True)
def _no_news_cli(monkeypatch):
    """뉴스 자동 분석 실행기를 토요일 고정 시계 + 실제 CLI 를 띄우면 실패하는 spawn 으로 바꾼다.

    어떤 테스트(대시보드 lifespan 의 1분 루프 포함)도 실제 Claude Code CLI 를 실행할 수 없다.
    """
    from datetime import datetime

    from strategy_builder.runtime import news_auto
    from strategy_builder.strategies.news import SEOUL

    def no_spawn(*args, **kwargs):
        raise AssertionError("테스트에서 실제 Claude Code CLI 실행 금지")

    runner = news_auto.NewsAutoRunner(
        now=lambda: datetime(2026, 11, 28, 12, 0, tzinfo=SEOUL), spawn=no_spawn, find=lambda: "claude")
    monkeypatch.setattr(news_auto, "AUTO", runner)


# 테스트가 실제 .env 값(계좌·포트·검토기·상한 등)에 기대지 않게 비운다. main/dashboard 는 import 때
# load_dotenv 를 하므로, 이 픽스처가 없으면 실제 .env 설정이 테스트 결과를 바꿀 수 있다.
_SCRUB_ENV = ("DASHBOARD_TOKEN", "DASHBOARD_HOST",
              "DASHBOARD_ALLOWED_HOSTS", "DASHBOARD_PORT_DEMO", "DASHBOARD_PORT_REAL", "DASHBOARD_PEER_URL",
              "MAX_ORDER_AMOUNT", "AUTO_START_BOT", "TRADE_REVIEWER", "STRATEGY", "REVIEW_LOG_PATH",
              "DATA_RETENTION_DAYS", "TICK_COMPRESS_DAYS", "CONSOLE_LOG_LEVEL", "DISCORD_WEBHOOK_URL",
              "ALLOC_MAX_BUDGET", "OVERNIGHT_MAX_BUDGET")


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch):
    for name in _SCRUB_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("KEEP_AWAKE", "0")  # 세션을 돌리는 테스트가 실제로 PC 대기 방지를 켜지 않게
    from strategy_builder.runtime import keep_awake
    monkeypatch.setattr(keep_awake, "_IS_WINDOWS", False)  # 세션 테스트가 실제 PC 전원 상태(배터리 경고)를 읽지 않게
    from strategy_builder.runtime import BOT_STATE
    monkeypatch.setattr(BOT_STATE, "_notifier", None)  # 앞 테스트가 단 알림기가 남지 않게 (실제 디스코드는 부르지 않는다)


DASHBOARD_BASE_URL = "http://127.0.0.1:8100"


def dashboard_client(app, client_ip="127.0.0.1", headers=None, **kw):
    """대시보드 TestClient - 화면(app.js)이 보내는 요청과 같은 모양: 루프백 접속, Host 127.0.0.1, X-Dashboard-Client 헤더.

    Args:
        app: FastAPI 앱.
        client_ip: 접속한 쪽 주소 (외부 접속 시험은 LAN 주소를 준다).
        headers: 더할 기본 헤더.
        **kw: TestClient 에 그대로 넘길 인자.
    """
    from fastapi.testclient import TestClient

    return TestClient(app, base_url=DASHBOARD_BASE_URL, client=(client_ip, 50000),
                      headers={"X-Dashboard-Client": "1", **(headers or {})}, **kw)


@pytest.fixture
def client(tmp_path, monkeypatch):
    """모의 계좌 대시보드 TestClient (설정·검토 기록은 임시 폴더)"""
    import main

    from strategy_builder.runtime import BOT_STATE
    from strategy_builder.runtime import settings as settings_mod

    monkeypatch.setattr(settings_mod, "DEFAULT_PATH", tmp_path / "bot_settings.json")
    monkeypatch.setattr(main, "REVIEW_LOG_PATH", str(tmp_path / "reviews.jsonl"))
    monkeypatch.setattr(main, "ENV_DV", "demo")
    BOT_STATE.reset()
    from dashboard.app import app
    with dashboard_client(app) as c:
        yield c
    BOT_STATE.reset()


class HttpResp:
    """requests.Response 흉내 (실제 kis_auth 테스트용)"""

    def __init__(self, status, body):
        import json as _json
        self.status_code, self.text = status, _json.dumps(body, ensure_ascii=False)
        self._body, self.headers = body, {}

    def json(self):
        return self._body


@pytest.fixture
def real_ka(tmp_path, monkeypatch):
    """임시 설정 폴더로 실제 kis_auth 모듈을 불러온다 (네트워크 호출은 테스트가 가짜로 바꾼다)"""
    import importlib

    fake = sys.modules.pop("kis_auth")
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "kis_devlp.yaml").write_text('my_app: a\nmy_sec: b\npaper_app: c\npaper_sec: d\nmy_htsid: h\n'
                                        'my_acct_stock: "1"\nmy_paper_stock: "2"\nmy_prod: "01"\nmy_agent: x\n',
                                        encoding="utf-8")
    monkeypatch.setenv("KIS_CONFIG_DIR", str(cfg))
    try:
        ka = importlib.import_module("kis_auth")
        ka.changeTREnv("TOKEN", "prod", "01")
        monkeypatch.setattr(ka.time, "sleep", lambda s: None)
        yield ka
    finally:
        sys.modules["kis_auth"] = fake
