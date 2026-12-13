"""kis_auth.py 전체 단위 테스트 (실제 모듈 + 임시 설정 폴더, 네트워크 없음).

- 항상 conftest 의 ``real_ka`` 픽스처로 불러온다 (가짜 앱키가 든 임시 config 폴더). 모듈 최상단에서
  ``import kis_auth`` 를 하지 않는다 - conftest 가 가짜 모듈을 sys.modules 에 넣어 둔다.
- ``ka`` 픽스처가 requests.get/post 와 websockets.connect 를 "호출되면 실패" 로 막는다. 네트워크가
  필요한 테스트는 개별로 가짜 함수를 다시 넣는다.
- 의도적으로 다루지 않는 것: 실제 웹소켓 접속 (``KISWebSocket.__runner``/``start`` 는 가짜 connect 로만).
"""

from __future__ import annotations

import asyncio
import base64
import gc
import importlib
import json
import logging
import os
import threading
import time as _time_mod
from datetime import datetime, timedelta

import pytest
import requests
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

from strategy_builder.runtime import log_analysis as la
from tests.conftest import HttpResp

_REAL_SLEEP = _time_mod.sleep  # real_ka 가 time.sleep 을 무력화하기 전에 잡아 둔다 (동시성 테스트용)

SECRETS = ("SECRET_APPKEY_zz9", "SECRET_APPSEC_zz9", "SECRET_TOKEN_zz9", "SECRET_APPROVAL_zz9")


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _resp(status: int, body, headers: dict | None = None) -> HttpResp:
    r = HttpResp(status, body)
    if headers:
        r.headers = headers
    return r


class TextResp:
    """JSON 이 아닌 본문 (json() 이 ValueError)"""

    def __init__(self, status: int, text: str) -> None:
        self.status_code, self.text, self.headers = status, text, {}

    def json(self):
        raise ValueError("Expecting value")


OK_BODY = {"rt_cd": "0", "msg_cd": "MCA00000", "msg1": "정상처리", "output": {"x": "1"}}


@pytest.fixture(autouse=True)
def _kis_auth_logs_debug(caplog):
    """kis_auth 로거를 DEBUG 까지 잡는다 (디버그 출력이 print 대신 logging 으로 나간다)."""
    caplog.set_level(logging.DEBUG, logger="kis_auth")


def _logs(caplog) -> str:
    """지금까지 kis_auth 가 남긴 로그 메시지를 줄바꿈으로 이어 돌려주고 비운다 (예전 출력 캡처 대신)."""
    text = "\n".join(r.getMessage() for r in caplog.records)
    caplog.clear()
    return text


@pytest.fixture
def ka(real_ka, monkeypatch, tmp_path):
    """real_ka + 네트워크 차단 + 토큰 경로가 임시 폴더인지 확인"""
    unexpected: list = []

    def _blocked(name):
        def f(*a, **k):
            unexpected.append(name)
            pytest.fail(f"unexpected network call: {name}")  # BaseException 계열 - except Exception 에 안 잡힘
        return f

    monkeypatch.setattr(real_ka.requests, "get", _blocked("requests.get"))
    monkeypatch.setattr(real_ka.requests, "post", _blocked("requests.post"))
    # 조회는 연결을 다시 쓰는 세션(_http_get)으로 나간다 (2026-10-18) - requests.get 을 막아도 그 길은 안 막힘
    monkeypatch.setattr(real_ka, "_http_get", _blocked("_http_get"))
    monkeypatch.setattr(real_ka.websockets, "connect", _blocked("websockets.connect"))
    cfg = str(tmp_path / "cfg")
    assert os.path.normcase(real_ka.config_root) == os.path.normcase(cfg)
    assert os.path.normcase(os.path.dirname(real_ka.token_path("prod"))) == os.path.normcase(cfg)
    assert os.path.normcase(os.path.dirname(real_ka.token_tmp)) == os.path.normcase(cfg)
    yield real_ka
    assert not unexpected, unexpected


# ---------------------------------------------------------------------------
# 작은 도우미
# ---------------------------------------------------------------------------

def test_clear_console_uses_os_system(ka, monkeypatch):
    seen = []
    monkeypatch.setattr(ka.os, "system", lambda cmd: seen.append(cmd) or 0)
    assert ka.clearConsole() == 0
    assert seen == ["cls" if os.name in ("nt", "dos") else "clear"]


def test_svr_keys_and_masked(ka):
    assert ka._svr_keys("prod") == ("my_app", "my_sec")
    assert ka._svr_keys("vps") == ("paper_app", "paper_sec")
    with pytest.raises(ValueError, match="prod"):
        ka._svr_keys("real")
    m = ka._masked({"AppKey": "k", "SecretKey": "s", "approval_key": "a", "tr_id": "T"})
    assert m == {"AppKey": "***", "SecretKey": "***", "approval_key": "***", "tr_id": "T"}


def test_default_urls_filled_and_getenv(ka):
    env = ka.getEnv()
    for k, v in ka._DEFAULT_URLS.items():
        assert env[k] == v
    assert ka.getTREnv().my_token == "TOKEN" and ka.isPaperTrading() is False


def test_get_result_object(ka):
    r = ka._getResultObject({"a": 1, "b": "x"})
    assert (r.a, r.b) == (1, "x")


# ---------------------------------------------------------------------------
# 토큰 파일
# ---------------------------------------------------------------------------

def test_token_path_format(ka):
    assert ka.token_path("vps", "20250101").endswith(os.sep + "KIS20250101-vps")
    today = datetime.today().strftime("%Y%m%d")
    assert os.path.basename(ka.token_path()) == f"KIS{today}-prod"


def test_save_and_read_valid_token(ka):
    exp = datetime.now().replace(microsecond=0) + timedelta(hours=6)
    ka.save_token("TOK1", _fmt(exp), "vps")
    path = ka.token_path("vps")
    assert os.path.exists(path)
    with open(path, encoding="utf-8") as f:
        text = f.read()
    assert "token: TOK1" in text and "svr: vps" in text
    assert ka.read_token("vps") == "TOK1"
    assert ka._read_token_entry("vps") == ("TOK1", exp)
    assert ka.read_token("prod") is None  # 다른 서버 파일은 보지 않음


def test_save_token_bad_date_raises(ka):
    with pytest.raises(ValueError):
        ka.save_token("T", "2099/01/01", "prod")
    assert not os.path.exists(ka.token_path("prod"))


def test_expired_token_not_read(ka):
    ka.save_token("OLD", _fmt(datetime.now() - timedelta(hours=1)), "prod")
    assert ka.read_token("prod") is None


def test_token_margin_boundary(ka):
    path = ka.token_path("prod")
    ok = datetime.now().replace(microsecond=0) + ka._TOKEN_MARGIN + timedelta(minutes=2)
    ka.save_token("EDGE", _fmt(ok), "prod")
    assert ka._read_token_file(path, "prod") == ("EDGE", ok)
    ka.save_token("EDGE", _fmt(datetime.now() + ka._TOKEN_MARGIN - timedelta(minutes=1)), "prod")
    assert ka._read_token_file(path, "prod") is None


def test_token_file_for_other_server_rejected(ka):
    path = ka.token_path("prod")
    exp = _fmt(datetime.now() + timedelta(hours=5))
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"token: X\nvalid-date: {exp}\nsvr: vps\n")
    assert ka.read_token("prod") is None


def test_legacy_filename_fallback(ka):
    legacy = ka.token_path("prod").rsplit("-", 1)[0]
    assert os.path.normcase(legacy) == os.path.normcase(ka.token_tmp)
    exp = _fmt(datetime.now() + timedelta(hours=5))
    with open(legacy, "w", encoding="utf-8") as f:  # svr 없는 예전 파일 → prod 로 간주
        f.write(f"token: LEGACY\nvalid-date: {exp}\n")
    assert ka.read_token("prod") == "LEGACY"
    assert ka.read_token("vps") is None
    # 서버별 파일이 있으면 그것이 우선
    ka.save_token("NEW", exp, "prod")
    assert ka.read_token("prod") == "NEW"


def test_missing_file_returns_none(ka):
    assert ka._read_token_file(os.path.join(ka.config_root, "nope"), "prod") is None
    assert ka.read_token("prod") is None


@pytest.mark.parametrize("content", ["", "token: X\n", "valid-date: 2099-01-01 00:00:00\n", "- a\n- b\n"])
def test_token_file_missing_keys(ka, content):
    path = ka.token_path("prod")
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    if content.startswith("- "):  # 목록 yaml: 'token' in list → False → None
        assert ka._read_token_file(path, "prod") is None
    else:
        assert ka.read_token("prod") is None


def test_corrupt_yaml_logs_warning(ka, caplog):
    path = ka.token_path("prod")
    with open(path, "w", encoding="utf-8") as f:
        f.write("token: [unclosed\nvalid-date: {\n")
    with caplog.at_level("WARNING"):
        assert ka.read_token("prod") is None
    assert "토큰 파일을 읽지 못해" in caplog.text


def test_string_valid_date_parsed(ka):
    path = ka.token_path("prod")
    exp = datetime.now().replace(microsecond=0) + timedelta(hours=3)
    with open(path, "w", encoding="utf-8") as f:
        f.write(f'token: STR\nvalid-date: "{_fmt(exp)}"\nsvr: prod\n')
    assert ka._read_token_entry("prod") == ("STR", exp)


def test_unparseable_valid_date_string(ka, caplog):
    path = ka.token_path("prod")
    with open(path, "w", encoding="utf-8") as f:
        f.write("token: BAD\nvalid-date: tomorrow\nsvr: prod\n")
    with caplog.at_level("WARNING"):
        assert ka.read_token("prod") is None
    assert "ValueError" in caplog.text


# ---------------------------------------------------------------------------
# auth()
# ---------------------------------------------------------------------------

def _token_body(token="NEWTOK", hours=24):
    exp = datetime.now().replace(microsecond=0) + timedelta(hours=hours)
    return {"access_token": token, "access_token_token_expired": _fmt(exp),
            "token_type": "Bearer", "expires_in": 86400}, exp


def test_auth_issues_new_token(ka, monkeypatch):
    body, exp = _token_body()
    calls = []

    def post(url, data, headers, timeout):
        calls.append((url, json.loads(data), headers, timeout))
        return _resp(200, body)

    monkeypatch.setattr(ka.requests, "post", post)
    assert ka.auth("vps") is True
    url, payload, headers, timeout = calls[0]
    assert url == ka._DEFAULT_URLS["vps"] + "/oauth2/tokenP"
    assert payload == {"grant_type": "client_credentials", "appkey": "c", "appsecret": "d"}
    assert "authorization" not in headers and timeout == ka._AUTH_TIMEOUT
    assert ka.read_token("vps") == "NEWTOK"  # 임시 폴더에 저장됨
    assert ka._token_expiry == exp
    env = ka.getTREnv()
    assert (env.my_token, env.my_app, env.my_sec, env.my_acct) == ("NEWTOK", "c", "d", "2")
    assert ka._base_headers["authorization"] == "Bearer NEWTOK"
    assert ka._base_headers["appkey"] == "c" and ka._base_headers["appsecret"] == "d"
    assert ka._autoReAuth is True and ka._last_auth_svr == "vps" and ka.isPaperTrading()
    assert ka._smartSleep == ka._MIN_INTERVAL["vps"]


def test_auth_reuses_saved_token(ka):
    exp = datetime.now().replace(microsecond=0) + timedelta(hours=5)
    ka.save_token("SAVED", _fmt(exp), "prod")
    assert ka.auth("prod") is True  # requests.post 는 막혀 있음
    assert ka.getTREnv().my_token == "SAVED" and ka._token_expiry == exp
    assert ka._base_headers["authorization"] == "Bearer SAVED"


def test_auth_http_error(ka, monkeypatch, caplog):
    monkeypatch.setattr(ka.requests, "post", lambda *a, **k: _resp(403, {"error_code": "EGW00133"}))
    with caplog.at_level("ERROR"):
        assert ka.auth("prod") is False
    assert "HTTP 403" in caplog.text and ka._autoReAuth is False
    assert not os.path.exists(ka.token_path("prod"))


# 2026-10-20: 봇 시작이 다시 시도할지 가를 수 있게 실패 원인을 남긴다
@pytest.mark.parametrize("status,body,transient,detail", [
    (403, {"error_code": "EGW00133", "error_description": "1분당 1회"}, True, "HTTP 403 EGW00133"),
    (500, {"msg": "x"}, True, "HTTP 500"),
    (401, {"error_code": "EGW00103", "error_description": "유효하지 않은 AppKey"}, False, "HTTP 401"),
])
def test_auth_failure_http_kinds(ka, monkeypatch, status, body, transient, detail):
    monkeypatch.setattr(ka.requests, "post", lambda *a, **k: _resp(status, body))
    assert ka.auth("prod") is False
    assert ka.auth_failure() == {"kind": "http", "transient": transient, "detail": detail}


def test_auth_failure_network_error_and_cleared_on_success(ka, monkeypatch):
    def boom(*a, **k):
        raise requests.ConnectTimeout("slow")

    monkeypatch.setattr(ka.requests, "post", boom)
    assert ka.auth("prod") is False
    assert ka.auth_failure() == {"kind": "network", "transient": True, "detail": "ConnectTimeout (connect_timeout)"}
    body, _ = _token_body()
    monkeypatch.setattr(ka.requests, "post", lambda *a, **k: _resp(200, body))
    assert ka.auth("prod") is True and ka.auth_failure() is None


def test_auth_failure_unexpected_error_is_not_transient(ka, monkeypatch):
    monkeypatch.setattr(ka.requests, "post", lambda *a, **k: _resp(200, {"error": "?"}))
    assert ka.auth("prod") is False
    fail = ka.auth_failure()
    assert fail["kind"] == "error" and fail["transient"] is False


def test_auth_request_exception(ka, monkeypatch, caplog):
    def boom(*a, **k):
        raise requests.ConnectionError("down")

    monkeypatch.setattr(ka.requests, "post", boom)
    with caplog.at_level("ERROR"):
        assert ka.auth("prod") is False
    assert "ConnectionError" in caplog.text


def test_auth_json_without_access_token(ka, monkeypatch, caplog):
    monkeypatch.setattr(ka.requests, "post", lambda *a, **k: _resp(200, {"error": "?"}))
    with caplog.at_level("ERROR"):
        assert ka.auth("prod") is False  # 예외를 올리지 않음
    assert "KIS 인증 실패" in caplog.text


def test_auth_missing_account_key_returns_false(ka, monkeypatch):
    body, _ = _token_body()
    monkeypatch.setattr(ka.requests, "post", lambda *a, **k: _resp(200, body))
    assert ka.auth("prod", "03") is False  # my_acct_future 없음 → KeyError → False


def test_auth_debug_print_has_no_secrets(ka, monkeypatch, caplog):
    monkeypatch.setitem(ka._cfg, "my_app", SECRETS[0])
    monkeypatch.setitem(ka._cfg, "my_sec", SECRETS[1])
    body, _ = _token_body(SECRETS[2])
    monkeypatch.setattr(ka.requests, "post", lambda *a, **k: _resp(200, body))
    ka._DEBUG = True
    assert ka.auth("prod") is True
    out = _logs(caplog)
    assert "get AUTH Key completed!" in out
    assert not any(s in out for s in SECRETS)


# ---------------------------------------------------------------------------
# reAuth / _token_stale / _getBaseHeader
# ---------------------------------------------------------------------------

def _record_auth(ka, monkeypatch, result=True):
    calls = []

    def auth(svr="prod", product="01", url=None, force=False):
        calls.append((svr, product) + (("force",) if force else ()))
        if result:
            ka._token_expiry = datetime.now() + timedelta(hours=20)
        return result

    monkeypatch.setattr(ka, "auth", auth)
    return calls


def test_reauth_skipped_when_fresh(ka, monkeypatch):
    calls = _record_auth(ka, monkeypatch)
    ka._token_expiry = datetime.now() + timedelta(hours=1)
    ka.reAuth()
    assert calls == []


def test_reauth_when_expiry_near(ka, monkeypatch):
    calls = _record_auth(ka, monkeypatch)
    ka._last_auth_svr, ka._last_auth_product = "vps", "01"
    ka._token_expiry = datetime.now() + timedelta(minutes=5)
    ka.reAuth()
    assert calls == [("vps", "01")]


def test_reauth_24h_fallback(ka, monkeypatch):
    calls = _record_auth(ka, monkeypatch)
    ka._token_expiry = None
    ka._last_auth_time = datetime.now() - timedelta(hours=1)
    ka.reAuth()
    assert calls == []
    ka._last_auth_time = datetime.now() - timedelta(hours=25)
    ka.reAuth()
    assert calls == [("prod", "01")]


def test_reauth_force_and_explicit_args(ka, monkeypatch):
    calls = _record_auth(ka, monkeypatch)
    ka._token_expiry = datetime.now() + timedelta(hours=10)
    ka.reAuth("vps", "22", force=True)
    assert calls == [("vps", "22", "force")]  # 강제 재발급은 저장된 토큰을 쓰지 않게 auth 에도 force 로


def test_reauth_backoff_window(ka, monkeypatch, caplog):
    calls = _record_auth(ka, monkeypatch, result=False)
    with caplog.at_level("ERROR"):
        ka.reAuth(force=True)
    assert "재발급 실패" in caplog.text
    assert ka._next_auth_attempt > _time_mod.monotonic() + ka._AUTH_RETRY_SEC - 5
    ka.reAuth(force=True)
    assert len(calls) == 1
    ka._next_auth_attempt = 0.0  # 대기 시간 경과
    ka.reAuth(force=True)
    assert len(calls) == 2


def test_reauth_concurrent_threads_issue_once(ka, monkeypatch):
    calls = []

    def slow_auth(svr="prod", product="01", url=None):
        calls.append(svr)
        _REAL_SLEEP(0.1)  # 다른 스레드가 잠금 앞에서 기다리게
        ka._token_expiry = datetime.now() + timedelta(hours=20)
        return True

    monkeypatch.setattr(ka, "auth", slow_auth)
    ka._token_expiry = datetime.now() - timedelta(minutes=1)
    n = 8
    barrier = threading.Barrier(n)

    def worker():
        barrier.wait()
        ka.reAuth()

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert calls == ["prod"]


def test_get_base_header_triggers_reauth_and_copies(ka, monkeypatch):
    calls = _record_auth(ka, monkeypatch)
    ka._autoReAuth = False
    h = ka._getBaseHeader()
    h["x"] = "y"
    assert "x" not in ka._base_headers and calls == []
    ka._autoReAuth = True
    ka._token_expiry = datetime.now() - timedelta(minutes=1)
    ka._getBaseHeader()
    assert calls == [("prod", "01")]


# ---------------------------------------------------------------------------
# changeTREnv / smart_sleep / 환경변수
# ---------------------------------------------------------------------------

def test_change_trenv_prod_and_vps(ka):
    ka.changeTREnv("P", "prod", "01")
    e = ka.getTREnv()
    assert (e.my_app, e.my_sec, e.my_acct, e.my_prod, e.my_htsid, e.my_token) == ("a", "b", "1", "01", "h", "P")
    assert e.my_url == ka._DEFAULT_URLS["prod"] and e.my_url_ws == ka._DEFAULT_URLS["ops"]
    assert not ka.isPaperTrading() and ka._smartSleep == ka._MIN_INTERVAL["prod"]

    ka.changeTREnv(None, "vps", "01")  # 토큰 유지
    e = ka.getTREnv()
    assert (e.my_app, e.my_sec, e.my_acct, e.my_token) == ("c", "d", "2", "P")
    assert e.my_url == ka._DEFAULT_URLS["vps"] and e.my_url_ws == ka._DEFAULT_URLS["vops"]
    assert ka.isPaperTrading() and ka._smartSleep == ka._MIN_INTERVAL["vps"]


def test_change_trenv_without_previous_env(ka):
    ka._TRENV = tuple()
    ka.changeTREnv("", "prod", "01")
    assert ka.getTREnv().my_token == ""


def test_change_trenv_invalid_svr(ka):
    with pytest.raises(ValueError):
        ka.changeTREnv("T", "demo", "01")


@pytest.mark.parametrize("svr,product,key", [("prod", "03", "my_acct_future"), ("prod", "08", "my_acct_future"),
                                             ("vps", "03", "my_paper_future")])
def test_change_trenv_future_account_keys(ka, monkeypatch, svr, product, key):
    with pytest.raises(KeyError, match=key):
        ka.changeTREnv("T", svr, product)
    monkeypatch.setitem(ka._cfg, key, "99999999")
    ka.changeTREnv("T", svr, product)
    assert ka.getTREnv().my_acct == "99999999" and ka.getTREnv().my_prod == product


@pytest.mark.parametrize("svr,product", [("prod", "22"), ("prod", "29"), ("vps", "08")])
def test_change_trenv_stock_account_for_other_products(ka, svr, product):
    ka.changeTREnv("T", svr, product)
    assert ka.getTREnv().my_acct == ("1" if svr == "prod" else "2")


def test_min_interval_from_env(ka, monkeypatch):
    monkeypatch.setenv("KIS_MIN_INTERVAL_REAL", "0.2")
    monkeypatch.setenv("KIS_MIN_INTERVAL_DEMO", "1.5")
    monkeypatch.setenv("KIS_RATE_LIMIT_RETRIES", "5")
    monkeypatch.setenv("KIS_TIMEOUT_SEC", "7")
    monkeypatch.setenv("KIS_AUTH_TIMEOUT_SEC", "45")
    mod = importlib.reload(ka)
    assert mod._MIN_INTERVAL == {"prod": 0.2, "vps": 1.5}
    assert (mod._RATE_LIMIT_RETRIES, mod._REQUEST_TIMEOUT, mod._AUTH_TIMEOUT) == (5, 7.0, 45.0)
    mod.changeTREnv("T", "vps", "01")
    assert mod._smartSleep == 1.5
    mod.changeTREnv("T", "prod", "01")
    assert mod._smartSleep == 0.2


def test_min_interval_invalid_env_uses_default(ka, monkeypatch):
    monkeypatch.setenv("KIS_MIN_INTERVAL_REAL", "abc")
    monkeypatch.setenv("KIS_MIN_INTERVAL_DEMO", "99")  # 범위 밖
    mod = importlib.reload(ka)
    assert mod._MIN_INTERVAL == {"prod": 0.05, "vps": 0.5}


def test_smart_sleep(ka, monkeypatch, caplog):
    slept = []
    monkeypatch.setattr(ka.time, "sleep", slept.append)
    ka.changeTREnv("T", "vps", "01")
    ka.smart_sleep()
    assert slept == [ka._MIN_INTERVAL["vps"]] and _logs(caplog) == ""
    ka._DEBUG = True
    ka.smart_sleep()
    assert "[RateLimit] Sleeping" in _logs(caplog)


# ---------------------------------------------------------------------------
# set_order_hash_key
# ---------------------------------------------------------------------------

def test_set_order_hash_key_success(ka, monkeypatch):
    seen = []

    def post(url, data, headers, timeout):
        seen.append((url, json.loads(data), timeout))
        return _resp(200, {"HASH": "abc123", "BODY": {}})

    monkeypatch.setattr(ka.requests, "post", post)
    h = {"tr_id": "T"}
    ka.set_order_hash_key(h, {"PDNO": "005930"})
    assert h["hashkey"] == "abc123"
    assert seen == [(ka.getTREnv().my_url + "/uapi/hashkey", {"PDNO": "005930"}, ka._REQUEST_TIMEOUT)]


def test_set_order_hash_key_failure(ka, monkeypatch, caplog):
    monkeypatch.setattr(ka.requests, "post", lambda *a, **k: _resp(500, {}))
    h = {"tr_id": "T"}
    with caplog.at_level("ERROR"):
        ka.set_order_hash_key(h, {})
    assert h == {"tr_id": "T"} and "hashkey" in caplog.text


# ---------------------------------------------------------------------------
# APIResp / APIRespError
# ---------------------------------------------------------------------------

def test_apiresp_getters_and_print(ka, caplog):
    raw = _resp(200, {"rt_cd": "1", "msg_cd": "APBK0919", "msg1": "잔고부족"},
                headers={"tr_cont": "M", "tr_id": "TTTC8434R", "Content-Type": "application/json"})
    r = ka.APIResp(raw)
    assert r.getResCode() == 200 and r.getResponse() is raw and not r.isOK()
    assert (r.getErrorCode(), r.getErrorMessage()) == ("APBK0919", "잔고부족")
    assert r.getHeader()._fields == ("tr_cont", "tr_id")  # 소문자 헤더만
    assert r.getHeader().tr_cont == "M"
    r.printAll()
    out = _logs(caplog)
    assert "<Header>" in out and "-tr_cont: M" in out and "-msg1: 잔고부족" in out
    r.printError("/x")
    out = _logs(caplog)
    assert "Error in response:" in out and "APBK0919" in out and "/x" in out


def test_apiresp_without_msg_fields(ka):
    r = ka.APIResp(_resp(200, {"rt_cd": "0"}))
    assert r.isOK() and r.getErrorCode() == "" and r.getErrorMessage() == ""


def test_apiresp_rejects_non_object(ka):
    with pytest.raises(ValueError):
        ka.APIResp(_resp(200, [1]))
    with pytest.raises(ValueError):
        ka.APIResp(TextResp(200, "<html>"))


def test_apiresp_error_objects(ka, caplog):
    e = ka.APIRespError(502, "Bad Gateway")
    assert not e.isOK() and e.getErrorCode() == "502" and e.getErrorMessage() == "Bad Gateway"
    body, header = e.getBody(), e.getHeader()
    assert body.rt_cd is None and body.anything is None
    assert header.tr_cont == "" and header.whatever == ""
    e.printAll()
    out = _logs(caplog)
    assert "Status Code: 502" in out and "Error Message: Bad Gateway" in out
    e.printError()
    assert _logs(caplog).strip() == "Error Code : 502 | Bad Gateway"
    e.printError("/u")
    assert "URL: /u" in _logs(caplog)


@pytest.mark.parametrize("text,code,msg", [
    ("", "0", ""),
    ('{"msg_cd": "EGW00201", "msg1": "초당"}', "EGW00201", "초당"),
    ('{"msg_cd": "X1", "msg1": ""}', "X1", '{"msg_cd": "X1", "msg1": ""}'),  # msg1 없으면 원문
    ('{"rt_cd": "1"}', "500", '{"rt_cd": "1"}'),
    ("[1, 2]", "500", "[1, 2]"),
    ("not json", "500", "not json"),
])
def test_apiresp_error_parses_kis_body(ka, text, code, msg):
    e = ka.APIRespError(0 if code == "0" else 500, text)
    assert (e.getErrorCode(), e.getErrorMessage()) == (code, msg)


def test_apiresp_error_non_string_text(ka):
    e = ka.APIRespError(0, 123)  # json.loads(int) → TypeError 는 무시
    assert e.getErrorCode() == "0" and e.getErrorMessage() == 123


# ---------------------------------------------------------------------------
# _url_fetch
# ---------------------------------------------------------------------------

def test_url_fetch_get_ok(ka, monkeypatch):
    seen = []

    def get(url, headers, params, timeout):
        seen.append((url, headers, params, timeout))
        return _resp(200, OK_BODY, headers={"tr_cont": "F"})

    monkeypatch.setattr(ka, "_http_get", get)
    res = ka._url_fetch("/uapi/x", "FHKST01010100", "N", {"FID": "005930"})
    assert res.isOK() and res.getBody().output == {"x": "1"} and res.getHeader().tr_cont == "F"
    url, headers, params, timeout = seen[0]
    assert url == ka._DEFAULT_URLS["prod"] + "/uapi/x"
    assert headers["tr_id"] == "FHKST01010100" and headers["custtype"] == "P" and headers["tr_cont"] == "N"
    assert params == {"FID": "005930"} and timeout == (ka._CONNECT_TIMEOUT, ka._REQUEST_TIMEOUT)


def test_url_fetch_post_ok(ka, monkeypatch):
    seen = []

    def post(url, headers, data, timeout):
        seen.append(json.loads(data))
        return _resp(200, OK_BODY)

    monkeypatch.setattr(ka.requests, "post", post)
    res = ka._url_fetch("/uapi/order", "TTTC0802U", "", {"ORD_QTY": "1"}, postFlag=True)
    assert res.isOK() and seen == [{"ORD_QTY": "1"}]


def test_url_fetch_non_json_200(ka, monkeypatch, caplog):
    monkeypatch.setattr(ka, "_http_get", lambda *a, **k: TextResp(200, "<html>oops</html>"))
    with caplog.at_level("ERROR"):
        res = ka._url_fetch("/x", "FHKST01010100", "", {})
    assert isinstance(res, ka.APIRespError) and not res.isOK()
    assert res.getErrorCode() == "200" and res.getErrorMessage() == "<html>oops</html>"
    assert "파싱 실패" in caplog.text


def test_url_fetch_array_body_error_code(ka, monkeypatch):
    monkeypatch.setattr(ka, "_http_get", lambda *a, **k: _resp(200, [1, 2]))
    res = ka._url_fetch("/x", "FHKST01010100", "", {})
    assert isinstance(res, ka.APIRespError) and res.getErrorCode() == "200"


def test_url_fetch_http_500_with_msg(ka, monkeypatch, caplog):
    body = {"rt_cd": "1", "msg_cd": "APBK0952", "msg1": "주문가능금액을 초과"}
    calls = []
    monkeypatch.setattr(ka, "_http_get", lambda *a, **k: calls.append(1) or _resp(500, body))
    with caplog.at_level("ERROR"):
        res = ka._url_fetch("/x", "FHKST01010100", "", {})
    assert len(calls) == 1 and res.status_code == 500
    assert (res.getErrorCode(), res.getErrorMessage()) == ("APBK0952", "주문가능금액을 초과")
    assert "KIS HTTP 500 /x" in caplog.text


@pytest.mark.parametrize("post_flag", [False, True])
def test_url_fetch_rate_limit_retries_then_error(ka, monkeypatch, caplog, post_flag):
    monkeypatch.setattr(ka, "_RATE_LIMIT_RETRIES", 3)
    slept, calls = [], []
    monkeypatch.setattr(ka.time, "sleep", slept.append)
    body = {"rt_cd": "1", "msg_cd": "EGW00201", "msg1": "초당 거래건수를 초과하였습니다."}
    monkeypatch.setattr(*((ka.requests, "post") if post_flag else (ka, "_http_get")),
                        lambda *a, **k: calls.append(1) or _resp(500, body))
    with caplog.at_level("WARNING"):
        res = ka._url_fetch("/x", "TTTC8434R", "", {}, postFlag=post_flag)
    assert len(calls) == 4 and res.getErrorCode() == "EGW00201"
    assert [s for s in slept if s in (1.0, 2.0, 3.0)] == [1.0, 2.0, 3.0]  # 백오프 (나머지는 limiter 대기)
    assert caplog.text.count("초당 호출 초과(EGW00201)") == 3


# 2026-10-19: 호가 폴링은 호출별 재시도 횟수·백오프를 줄인다 (공용 3회·1초 단위는 종목을 6초 멈췄다)
def test_url_fetch_per_call_rate_retries_and_backoff(ka, monkeypatch, caplog):
    monkeypatch.setattr(ka, "_RATE_LIMIT_RETRIES", 3)
    monkeypatch.setattr(ka, "_last_api_call_time", 0.0)
    slept, calls = [], []
    monkeypatch.setattr(ka.time, "sleep", slept.append)
    body = {"rt_cd": "1", "msg_cd": "EGW00201", "msg1": "초당 거래건수를 초과하였습니다."}
    monkeypatch.setattr(ka, "_http_get", lambda *a, **k: calls.append(1) or _resp(500, body))
    with caplog.at_level("WARNING"):
        res = ka._url_fetch("/x", "FHKST01010200", "", {}, rate_retries=1, rate_backoff=0.3)
    assert len(calls) == 2 and res.getErrorCode() == "EGW00201"
    assert 0.3 in slept and not any(s >= 1.0 for s in slept)
    assert "0.3s 후 재시도 1/1" in caplog.text
    # 다른 스레드의 다음 호출도 백오프만큼만 늦춘다 (1초가 아니라)
    assert ka._last_api_call_time - ka.time.monotonic() < 0.3


def test_url_fetch_zero_rate_retries_returns_at_once(ka, monkeypatch):
    calls = []
    monkeypatch.setattr(ka, "_http_get", lambda *a, **k: calls.append(1)
                        or _resp(500, {"msg_cd": "EGW00201", "msg1": "초당"}))
    assert ka._url_fetch("/x", "FHKST01010200", "", {}, rate_retries=0).getErrorCode() == "EGW00201"
    assert len(calls) == 1


# 마지막 "KIS HTTP …" 줄의 본문 코드로 보고서가 재시도 소진(초당 호출 초과)과 HTTP 오류를 가른다 (문구 계약)
@pytest.mark.parametrize("code,rate", [("EGW00201", "EGW00201"), ("EGW00215", "EGW00215"), ("APBK0952", None)])
def test_url_fetch_final_http_error_log_matches_report_contract(ka, monkeypatch, caplog, code, rate):
    url = "/uapi/domestic-stock/v1/trading/inquire-balance"
    monkeypatch.setattr(ka, "_http_get", lambda *a, **k: _resp(500, {"rt_cd": "1", "msg_cd": code, "msg1": "x"}))
    with caplog.at_level("ERROR"):
        ka._url_fetch(url, "TTTC8434R", "", {}, rate_retries=0)
    m = la._RE_HTTP.search(caplog.records[-1].getMessage())
    assert (m.group("status"), m.group("url"), m.group("rate")) == ("500", url, rate)


def test_url_fetch_ledger_limit_retried_for_get(ka, monkeypatch):
    responses = [_resp(500, {"msg_cd": "EGW00215", "msg1": "x"}), _resp(200, OK_BODY)]
    monkeypatch.setattr(ka, "_http_get", lambda *a, **k: responses.pop(0))
    assert ka._url_fetch("/x", "TTTC8434R", "", {}).isOK() and responses == []


def test_url_fetch_token_expired_still_failing(ka, monkeypatch):
    ka._autoReAuth = True
    ka._token_expiry = datetime.now() + timedelta(hours=5)
    auth_calls = []

    def auth(svr="prod", product="01", url=None, force=False):
        auth_calls.append(svr if force else "not forced")
        ka._base_headers["authorization"] = "Bearer NEW"
        return True

    monkeypatch.setattr(ka, "auth", auth)
    body = {"rt_cd": "1", "msg_cd": "EGW00121", "msg1": "유효하지 않은 token"}
    calls = []
    monkeypatch.setattr(ka, "_http_get", lambda url, headers, **k: calls.append(headers["authorization"])
                        or _resp(500, body))
    ka._base_headers["authorization"] = "Bearer OLD"
    res = ka._url_fetch("/x", "FHKST01010100", "", {})
    assert auth_calls == ["prod"] and calls == ["Bearer OLD", "Bearer NEW"]
    assert res.getErrorCode() == "EGW00121"


def test_url_fetch_token_expired_without_auto_reauth(ka, monkeypatch):
    ka._autoReAuth = False
    monkeypatch.setattr(ka, "auth", lambda *a, **k: pytest.fail("auth must not be called"))
    calls = []
    monkeypatch.setattr(ka, "_http_get", lambda *a, **k: calls.append(1)
                        or _resp(500, {"msg_cd": "EGW00123", "msg1": "만료"}))
    assert ka._url_fetch("/x", "FHKST01010100", "", {}).getErrorCode() == "EGW00123" and len(calls) == 1


# 2026-09-29 수정: 토큰 재발급 재시도는 초당 호출 초과 재시도 횟수와 따로 센다
def test_url_fetch_token_reauth_retries_even_with_zero_rate_retries(ka, monkeypatch):
    monkeypatch.setattr(ka, "_RATE_LIMIT_RETRIES", 0)
    ka._autoReAuth = True
    ka._token_expiry = datetime.now() + timedelta(hours=5)
    monkeypatch.setattr(ka, "auth", lambda *a, **k: True)
    responses = [_resp(500, {"msg_cd": "EGW00123", "msg1": "만료"}), _resp(200, OK_BODY)]
    monkeypatch.setattr(ka, "_http_get", lambda *a, **k: responses.pop(0))
    assert ka._url_fetch("/x", "FHKST01010100", "", {}).isOK()


def test_url_fetch_request_exception_not_retried(ka, monkeypatch, caplog):
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise requests.Timeout("read timed out")

    monkeypatch.setattr(ka.requests, "post", boom)
    with caplog.at_level("ERROR"):
        res = ka._url_fetch("/uapi/order", "TTTC0802U", "", {}, postFlag=True)
    assert len(calls) == 1 and res.status_code == 0 and res.getErrorCode() == "0"
    assert "read timed out" in res.getErrorMessage() and "KIS 요청 실패 /uapi/order | Timeout" in caplog.text


@pytest.mark.parametrize("ptr,paper,expected", [
    ("TTTC8434R", True, "VTTC8434R"), ("JTTT1002U", True, "VTTT1002U"), ("CTSC9115R", True, "VTSC9115R"),
    ("FHKST01010100", True, "FHKST01010100"), ("TTTC8434R", False, "TTTC8434R"),
])
def test_url_fetch_tr_id_paper_swap(ka, monkeypatch, ptr, paper, expected):
    ka.changeTREnv("T", "vps" if paper else "prod", "01")
    seen = []
    monkeypatch.setattr(ka, "_http_get", lambda url, headers, **k: seen.append((url, headers["tr_id"]))
                        or _resp(200, OK_BODY))
    ka._url_fetch("/x", ptr, "", {})
    assert seen[0][1] == expected
    assert seen[0][0].startswith(ka._DEFAULT_URLS["vps" if paper else "prod"])


def test_url_fetch_append_headers(ka, monkeypatch):
    seen = []
    monkeypatch.setattr(ka, "_http_get", lambda url, headers, **k: seen.append(dict(headers))
                        or _resp(200, OK_BODY))
    ka._url_fetch("/x", "FHKST01010100", "", {}, appendHeaders={"tr_cont": "N", "gt_uid": "G1"})
    ka._url_fetch("/x", "FHKST01010100", "", {}, appendHeaders={})
    assert seen[0]["tr_cont"] == "N" and seen[0]["gt_uid"] == "G1"
    assert "gt_uid" not in seen[1] and seen[1]["tr_cont"] == ""


def test_url_fetch_debug_masks_secrets(ka, monkeypatch, caplog):
    ka._base_headers.update({"appkey": SECRETS[0], "appsecret": SECRETS[1],
                             "authorization": f"Bearer {SECRETS[2]}"})
    monkeypatch.setattr(ka, "_http_get", lambda *a, **k: _resp(200, OK_BODY, headers={"tr_cont": "D"}))
    ka._DEBUG = True
    ka.changeTREnv("T", "vps", "01")
    ka._last_api_call_time = _time_mod.monotonic() + 100  # 대기 출력 경로
    res = ka._url_fetch("/x", "TTTC8434R", "", {"q": "1"})
    assert res.isOK()
    out = _logs(caplog)
    assert "< Sending Info >" in out and "TR: VTTC8434R" in out and "[RateLimit] Waiting" in out
    assert "'appkey': '***'" in out and "<Body>" in out and "-tr_cont: D" in out
    assert not any(s in out for s in SECRETS)


def test_url_fetch_rate_limiter_waits(ka, monkeypatch):
    slept = []
    monkeypatch.setattr(ka.time, "sleep", slept.append)
    monkeypatch.setattr(ka, "_http_get", lambda *a, **k: _resp(200, OK_BODY))
    ka.changeTREnv("T", "vps", "01")
    ka._last_api_call_time = _time_mod.monotonic()
    ka._url_fetch("/x", "FHKST01010100", "", {})
    assert len(slept) == 1 and 0 < slept[0] <= ka._MIN_INTERVAL["vps"]


# ---------------------------------------------------------------------------
# 웹소켓 샘플용 순수 도우미
# ---------------------------------------------------------------------------

def test_auth_ws_success(ka, monkeypatch, caplog):
    seen = []

    def post(url, data, headers, timeout):
        seen.append((url, json.loads(data)))
        return _resp(200, {"approval_key": SECRETS[3]})

    monkeypatch.setattr(ka.requests, "post", post)
    ka._DEBUG = True
    ka.auth_ws("vps", "01")
    assert seen == [(ka._DEFAULT_URLS["vps"] + "/oauth2/Approval",
                     {"grant_type": "client_credentials", "appkey": "c", "secretkey": "d"})]
    assert ka._base_headers_ws["approval_key"] == SECRETS[3]
    assert ka.getTREnv().my_token == "TOKEN" and ka.isPaperTrading()  # 토큰 유지, 모의 환경
    out = _logs(caplog)
    assert "get AUTH Key completed!" in out and SECRETS[3] not in out


def test_auth_ws_failure_and_bad_svr(ka, monkeypatch, caplog):
    monkeypatch.setattr(ka.requests, "post", lambda *a, **k: _resp(401, {"error": "x"}))
    with caplog.at_level("ERROR"):
        ka.auth_ws("prod")
    assert "approval_key" not in ka._base_headers_ws and "HTTP 401" in caplog.text
    with pytest.raises(ValueError):
        ka.auth_ws("nope")


def test_reauth_ws_and_ws_header(ka, monkeypatch):
    calls = []
    monkeypatch.setattr(ka, "auth_ws", lambda svr="prod", product="01": calls.append((svr, product)))
    ka._last_auth_ws_time = datetime.now()
    ka.reAuth_ws("vps", "01")
    assert calls == []
    ka._last_auth_ws_time = datetime.now() - timedelta(hours=25)
    ka.reAuth_ws("vps", "01")
    assert calls == [("vps", "01")]

    ka._autoReAuth = False
    h = ka._getBaseHeader_ws()
    h["x"] = 1
    assert h is not ka._base_headers_ws and "x" not in ka._base_headers_ws and len(calls) == 1
    ka._autoReAuth = True
    ka._getBaseHeader_ws()
    assert len(calls) == 2


def test_data_fetch_builds_message(ka, caplog):
    ka._base_headers_ws["approval_key"] = SECRETS[3]
    msg = ka.data_fetch("H0STCNT0", "1", {"tr_key": "005930"}, appendHeaders={"custtype": "B", "x": "y"})
    assert msg["header"]["tr_type"] == "1" and msg["header"]["custtype"] == "B" and msg["header"]["x"] == "y"
    assert msg["body"] == {"input": {"tr_id": "H0STCNT0", "tr_key": "005930"}}
    assert _logs(caplog) == ""
    ka._DEBUG = True
    msg = ka.data_fetch("H0STCNT0", "2", {"tr_key": "000660"}, appendHeaders={})
    assert msg["header"]["custtype"] == "P"
    out = _logs(caplog)
    assert "TR: H0STCNT0" in out and "'approval_key': '***'" in out and SECRETS[3] not in out


def test_system_resp_subscribe_ok_with_keys(ka):
    raw = json.dumps({"header": {"tr_id": "H0STCNT0", "tr_key": "005930", "encrypt": "Y"},
                      "body": {"rt_cd": "0", "msg_cd": "OPSP0000", "msg1": "SUBSCRIBE SUCCESS",
                               "output": {"iv": "IV", "key": "KEY"}}})
    r = ka.system_resp(raw)
    assert (r.isOk, r.tr_id, r.tr_key, r.encrypt, r.iv, r.ekey) == (True, "H0STCNT0", "005930", "Y", "IV", "KEY")
    assert r.isUnSub is False and r.isPingPong is False and r.tr_msg == "SUBSCRIBE SUCCESS"


def test_system_resp_unsubscribe_and_error(ka):
    raw = json.dumps({"header": {"tr_id": "H0STCNT0", "tr_key": "005930", "encrypt": "N"},
                      "body": {"rt_cd": "0", "msg1": "UNSUBSCRIBE SUCCESS"}})
    r = ka.system_resp(raw)
    assert r.isUnSub is True and r.iv is None and r.ekey is None
    raw = json.dumps({"header": {"tr_id": "H0STCNT0", "tr_key": "x", "encrypt": "N"},
                      "body": {"rt_cd": "1", "msg1": "ALREADY IN SUBSCRIBE"}})
    assert ka.system_resp(raw).isOk is False


def test_system_resp_pingpong_and_errors(ka):
    r = ka.system_resp(json.dumps({"header": {"tr_id": "PINGPONG", "datetime": "20260929090000"}}))
    assert r.isPingPong is True and r.tr_key is None and r.encrypt is None and r.isOk is False
    r = ka.system_resp(json.dumps({"header": {"tr_id": "H0STCNT0", "tr_key": "k", "encrypt": "N"}}))
    assert r.isPingPong is False
    with pytest.raises(json.JSONDecodeError):
        ka.system_resp("not json")
    with pytest.raises(KeyError):
        ka.system_resp(json.dumps({"header": {"tr_id": "H0STCNT0"}}))


def _encrypt(key: str, iv: str, text: str) -> str:
    c = AES.new(key.encode(), AES.MODE_CBC, iv.encode())
    return base64.b64encode(c.encrypt(pad(text.encode("utf-8"), AES.block_size))).decode()


def test_aes_cbc_base64_dec_roundtrip(ka):
    key, iv = "k" * 32, "i" * 16
    plain = "005930^093000^71000^가나다"
    assert ka.aes_cbc_base64_dec(key, iv, _encrypt(key, iv, plain)) == plain
    with pytest.raises(AttributeError):
        ka.aes_cbc_base64_dec(None, iv, "x")
    with pytest.raises(AttributeError):
        ka.aes_cbc_base64_dec(key, None, "x")


def test_add_open_map(ka):
    def req(tr_type, tr_key, **kw):
        return {}, []

    ka.add_open_map("req", req, "005930", {"env_dv": "real"})
    ka.add_open_map("req", req, ["000660", "035720"], {"ignored": True})
    ka.add_open_map("req", req, 12345)  # 다른 타입은 무시
    assert ka.open_map["req"] == {"func": req, "items": ["005930", "000660", "035720"],
                                  "kwargs": {"env_dv": "real"}}


def test_add_data_map(ka):
    ka.add_data_map("T1")
    assert ka.data_map["T1"] == {"columns": [], "encrypt": False, "key": None, "iv": None}
    ka.add_data_map("T1", columns=["a"], encrypt="Y", key="K", iv="I")
    ka.add_data_map("T1", encrypt="N")  # None 인 인자는 유지
    assert ka.data_map["T1"] == {"columns": ["a"], "encrypt": "N", "key": "K", "iv": "I"}


# ---------------------------------------------------------------------------
# KISWebSocket (가짜 웹소켓 객체만 사용 - 실제 접속 없음)
# ---------------------------------------------------------------------------

class FakeWS:
    def __init__(self, msgs=()):
        self.msgs, self.sent, self.pongs = list(msgs), [], []

    async def send(self, m):
        self.sent.append(m)

    async def pong(self, m):
        self.pongs.append(m)

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for m in self.msgs:
            yield m


def _make_request(ka):
    def ccnl(tr_type, tr_key, **kw):
        return ka.data_fetch("H0STCNT0", tr_type, {"tr_key": tr_key}), ["code", "price"]
    return ccnl


def test_ws_send_and_send_multiple(ka):
    ws, req = FakeWS(), _make_request(ka)
    client = ka.KISWebSocket("/tryitout", max_retries=2)
    assert client.api_url == "/tryitout" and client.max_retries == 2
    asyncio.run(client.send_multiple(ws, req, "1", "005930"))
    asyncio.run(client.send_multiple(ws, req, "1", ["000660", "035720"], {}))
    keys = [json.loads(m)["body"]["input"]["tr_key"] for m in ws.sent]
    assert keys == ["005930", "000660", "035720"]
    assert ka.data_map["H0STCNT0"]["columns"] == ["code", "price"]
    with pytest.raises(ValueError):
        asyncio.run(client.send_multiple(ws, req, "1", 5))


def test_ws_subscribe_registers_open_map(ka):
    req = _make_request(ka)
    ka.KISWebSocket.subscribe(req, ["005930"], {"k": 1})
    assert ka.open_map["ccnl"]["items"] == ["005930"] and ka.open_map["ccnl"]["kwargs"] == {"k": 1}


@pytest.mark.filterwarnings("ignore::RuntimeWarning")
@pytest.mark.xfail(strict=True, reason="BUG: KISWebSocket.unsubscribe 가 send_multiple 코루틴을 await 하지 않아 "
                                       "해제 요청이 전송되지 않는다")
def test_ws_unsubscribe_sends(ka):
    ws = FakeWS()
    ka.KISWebSocket("/x").unsubscribe(ws, _make_request(ka), ["005930"])
    gc.collect()
    assert len(ws.sent) == 1


def test_ws_subscriber_handles_data_system_and_pingpong(ka, caplog):
    key, iv = "q" * 32, "w" * 16
    ka.add_data_map("H0STCNT0", columns=["code", "price"])
    ka.add_data_map("H0STASP0", columns=["code", "ask"], encrypt="Y", key=key, iv=iv)
    sys_msg = json.dumps({"header": {"tr_id": "H0STCNT0", "tr_key": "005930", "encrypt": "N"},
                          "body": {"rt_cd": "0", "msg1": "SUBSCRIBE SUCCESS", "output": {"iv": "", "key": ""}}})
    ping = json.dumps({"header": {"tr_id": "PINGPONG", "datetime": "x"}})
    msgs = [sys_msg, "0|H0STCNT0|001|005930^71000",
            "1|H0STASP0|001|" + _encrypt(key, iv, "005930^71100"), ping]
    ws = FakeWS(msgs)
    got = []
    client = ka.KISWebSocket("/x")
    client.on_result = lambda w, tr_id, df, dm: got.append((tr_id, df.to_dict("records")))
    client.result_all_data = True
    asyncio.run(client._KISWebSocket__subscriber(ws))
    assert got[0] == ("H0STCNT0", [])  # 시스템 메시지도 전달 (빈 DataFrame)
    assert got[1] == ("H0STCNT0", [{"code": "005930", "price": "71000"}])
    assert got[2] == ("H0STASP0", [{"code": "005930", "ask": "71100"}])
    assert got[3] == ("PINGPONG", [])
    assert ws.pongs == [ping] and "[PINGPONG]" in _logs(caplog)
    assert ka.data_map["H0STCNT0"]["encrypt"] == "N"


@pytest.mark.xfail(strict=True, reason="BUG: 실시간 데이터 건수(d1[2], 예 '002')를 무시하고 한 줄 CSV 로 읽어, "
                                       "여러 건이 한 메시지에 오면 앞 건 필드가 DataFrame 인덱스로 밀려 데이터가 깨진다")
def test_ws_subscriber_splits_multi_record_message(ka):
    ka.add_data_map("H0STCNT0", columns=["code", "price"])
    got = []
    client = ka.KISWebSocket("/x")
    client.on_result = lambda w, tr_id, df, dm: got.append(df.to_dict("records"))
    asyncio.run(client._KISWebSocket__subscriber(FakeWS(["0|H0STCNT0|002|005930^71000^000660^120000"])))
    assert got == [[{"code": "005930", "price": "71000"}, {"code": "000660", "price": "120000"}]]


def test_ws_subscriber_skips_system_without_result_all(ka):
    got = []
    client = ka.KISWebSocket("/x")
    client.on_result = lambda *a: got.append(a)
    sys_msg = json.dumps({"header": {"tr_id": "H0STCNT0", "tr_key": "005930", "encrypt": "N"},
                          "body": {"rt_cd": "0", "msg1": "SUBSCRIBE SUCCESS"}})
    asyncio.run(client._KISWebSocket__subscriber(FakeWS([sys_msg])))
    assert got == []
    with pytest.raises(ValueError, match="data not found"):
        asyncio.run(client._KISWebSocket__subscriber(FakeWS(["0|H0STCNT0|001"])))


class _FakeConnect:
    def __init__(self, ws):
        self.ws = ws

    async def __aenter__(self):
        return self.ws

    async def __aexit__(self, *exc):
        return False


def test_ws_runner_with_fake_connect(ka, monkeypatch, caplog):
    """가짜 connect 로 접속→구독 전송→수신 종료→재접속 실패→재시도 한도 종료 흐름 (네트워크 없음)"""
    ka.changeTREnv("T", "vps", "01")
    ws = FakeWS([])
    urls = []

    def connect(url):
        urls.append(url)
        if len(urls) == 1:
            return _FakeConnect(ws)
        raise OSError("refused")

    async def no_sleep(_s):
        return None

    monkeypatch.setattr(ka.websockets, "connect", connect)
    monkeypatch.setattr(ka.asyncio, "sleep", no_sleep)
    ka.KISWebSocket.subscribe(_make_request(ka), ["005930", "000660"])
    client = ka.KISWebSocket("/tryitout", max_retries=2)
    cb = []
    client.start(lambda *a: cb.append(a), result_all_data=True)
    assert urls[0] == ka._DEFAULT_URLS["vops"] + "/tryitout" and len(urls) == 3
    assert len(ws.sent) == 2 and client.retry_count == 2
    assert client.result_all_data is True and "Connection exception" in _logs(caplog)


def test_ws_start_keyboard_interrupt(ka, monkeypatch, caplog):
    def connect(url):
        raise KeyboardInterrupt

    monkeypatch.setattr(ka.websockets, "connect", connect)
    ka.KISWebSocket("/x").start(lambda *a: None)
    assert "Closing by KeyboardInterrupt" in _logs(caplog)


def test_ws_runner_rejects_too_many_subscriptions(ka):
    for i in range(41):
        ka.add_open_map(f"r{i}", lambda *a: None, "005930")
    with pytest.raises(ValueError, match="40"):
        asyncio.run(ka.KISWebSocket("/x")._KISWebSocket__runner())
