"""
대시보드 접근 통제 (2026-10-18 점검 3단계)

- /api 는 화면(app.js)이 붙이는 X-Dashboard-Client 헤더가 있어야 한다 (/api/health·문서 제외). 다른 사이트가
  <img src=…/api/universe/quotes?force=1> 같은 단순 요청으로 KIS 호출을 쏟아 봇의 호출 한도를 먹지 못하게 -
  단순 요청에는 사용자 정의 헤더를 붙일 수 없고, 붙이면 CORS 사전 요청이 필요한데 허용하지 않는다.
- 교차 출처 읽기(CORS)는 /api/health 만 반대편 대시보드에 (예전엔 모든 GET - 계좌·설정·로그까지).
- 테스트 이름 "testserver" 는 운영 Host 허용 목록에서 뺐다 (Windows 는 한 단어 이름을 LAN 이 답할 수 있다).
- 루프백이 아닌 곳에서 온 접속은 DASHBOARD_TOKEN 이 있어야 받는다 (앱이 직접 검사 - uvicorn 직접 실행 등 대비).
- 실전 대시보드는 API 문서(/api/docs·openapi)를 닫는다. 토큰 비교는 바이트로(비ASCII 헤더 500 방지).
- 검증 오류 응답이 Infinity·NaN 입력을 되돌려 쓰다 500 이 나던 것 → 입력값 없이 422.
- 응답에 이 PC 의 경로(사용자 이름 포함)를 싣지 않는다. 보안 헤더(nosniff·frame-ancestors·CSP).
"""

import json
import re
from pathlib import Path

import pytest

import main
from strategy_builder.runtime import BOT_STATE, profile
from strategy_builder.runtime import settings as settings_mod
from tests.conftest import dashboard_client

ROOT = profile.PROJECT_ROOT
HOME = Path.home()


def _without_client_header(client, method, url, **kw):
    """기본 헤더(X-Dashboard-Client)를 뺀 요청 - 다른 사이트의 <img>·<form> 이 보내는 모양."""
    req = client.build_request(method, url, **kw)
    del req.headers["X-Dashboard-Client"]
    return client.send(req)


# =============================================================================
# 화면 헤더 (교차 사이트 단순 요청 차단)
# =============================================================================

def test_api_requires_dashboard_client_header(client):
    assert _without_client_header(client, "GET", "/api/status").status_code == 403
    assert _without_client_header(client, "POST", "/api/bot/stop").status_code == 403
    assert client.get("/api/status", headers={"X-Dashboard-Client": ""}).status_code == 403
    assert client.get("/api/status").status_code == 200


def test_cross_site_get_cannot_trigger_kis_calls(client, monkeypatch):
    c = client.app.state.controller

    async def quotes(force=False):
        pytest.fail("헤더 없는 요청이 KIS 조회까지 갔다")

    monkeypatch.setattr(c, "universe_quotes", quotes)
    monkeypatch.setattr(c, "account", quotes)
    assert _without_client_header(client, "GET", "/api/universe/quotes?force=1").status_code == 403
    assert _without_client_header(client, "GET", "/api/account?force=true").status_code == 403


def test_page_health_and_static_need_no_header(client):
    assert _without_client_header(client, "GET", "/").status_code == 200
    assert _without_client_header(client, "GET", "/static/app.js").status_code == 200
    assert _without_client_header(client, "GET", "/api/health").status_code == 200  # 반대편 탭이 교차 조회


def test_ui_sends_dashboard_client_header():
    js = (ROOT / "dashboard" / "static" / "app.js").read_text(encoding="utf-8")
    assert '"X-Dashboard-Client": "1"' in js  # api() 가 모든 요청에 붙인다


# =============================================================================
# CORS · Host
# =============================================================================

def test_cors_only_for_health(client):
    peer = "http://127.0.0.1:8101"
    assert client.get("/api/health", headers={"Origin": peer}).headers.get("access-control-allow-origin") == peer
    for path in ("/api/status", "/api/settings", "/api/logs", "/api/log-summary"):
        r = client.get(path, headers={"Origin": peer})
        assert r.status_code == 200 and "access-control-allow-origin" not in r.headers, path
    r = client.get("/api/health", headers={"Origin": "http://evil.example"})
    assert "access-control-allow-origin" not in r.headers


def test_cors_follows_configured_peer_port(client, monkeypatch):
    monkeypatch.setenv("DASHBOARD_PORT_REAL", "9101")
    r = client.get("/api/health", headers={"Origin": "http://localhost:9101"})
    assert r.headers.get("access-control-allow-origin") == "http://localhost:9101" and "Origin" in r.headers["vary"]


def test_testserver_host_is_not_allowed(client):
    assert client.get("/api/status", headers={"Host": "testserver"}).status_code == 403
    assert client.post("/api/bot/stop", headers={"Host": "testserver:8101", "Origin": "http://testserver:8101"}
                       ).status_code == 403


# =============================================================================
# 외부(루프백 아닌) 접속
# =============================================================================

def test_remote_client_needs_token(client, monkeypatch):
    lan = dashboard_client(client.app, client_ip="192.168.0.10")
    assert lan.get("/api/status").status_code == 403
    assert lan.get("/").status_code == 403  # 토큰이 없으면 화면도 주지 않는다
    monkeypatch.setenv("DASHBOARD_TOKEN", "secret")
    assert lan.get("/").status_code == 200
    assert lan.get("/api/status").status_code == 401
    assert lan.get("/api/status", headers={"X-Dashboard-Token": "secret"}).status_code == 200


@pytest.mark.parametrize("ip", ["127.0.0.1", "127.0.0.5", "::1", "::ffff:127.0.0.1"])
def test_loopback_clients_pass_without_token(client, ip):
    assert dashboard_client(client.app, client_ip=ip).get("/api/status").status_code == 200


def test_unknown_client_address_is_treated_as_remote(client):
    assert dashboard_client(client.app, client_ip="testclient").get("/api/status").status_code == 403


# =============================================================================
# 문서·토큰 비교·검증 오류
# =============================================================================

@pytest.fixture
def real_dash(tmp_path, monkeypatch):
    monkeypatch.setattr(settings_mod, "DEFAULT_PATH", tmp_path / "bot_settings.real.json")
    monkeypatch.setenv("KIS_ENV", "real")
    monkeypatch.setattr(main, "ENV_DV", "real")
    monkeypatch.setattr(main, "MAX_ORDER_AMOUNT", 100_000)
    BOT_STATE.reset()
    from dashboard.app import app
    with dashboard_client(app) as c:
        yield c
    BOT_STATE.reset()


def test_api_docs_closed_on_real(real_dash):
    for path in ("/api/docs", "/api/openapi.json", "/api/docs/oauth2-redirect"):
        assert real_dash.get(path).status_code == 404, path


def test_api_docs_open_on_demo_without_header(client):
    assert _without_client_header(client, "GET", "/api/openapi.json").status_code == 200  # 브라우저로 여는 문서
    assert _without_client_header(client, "GET", "/api/docs").status_code == 200


def test_non_ascii_token_is_401_not_500(client, monkeypatch):
    monkeypatch.setenv("DASHBOARD_TOKEN", "secret")
    assert client.get("/api/status", headers={"X-Dashboard-Token": b"\xe9"}).status_code == 401
    monkeypatch.setenv("DASHBOARD_TOKEN", "비밀토큰")
    assert client.get("/api/status", headers={"X-Dashboard-Token": "secret"}).status_code == 401


@pytest.mark.parametrize("bad", [float("inf"), float("-inf"), float("nan")])
def test_non_finite_json_is_422_not_500(client, bad):
    body = client.get("/api/settings").json()["settings"]
    body["max_order_amount"] = bad
    r = client.put("/api/settings", content=json.dumps(body), headers={"Content-Type": "application/json"})
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"][-1] == "max_order_amount" and "input" not in r.json()["detail"][0]


# =============================================================================
# 응답의 로컬 경로 · 보안 헤더
# =============================================================================

def _seed_crash(log_dir: Path) -> None:
    from datetime import date
    log_dir.mkdir(parents=True, exist_ok=True)
    exc = (f'Traceback (most recent call last):\n  File "{ROOT / "main.py"}", line 10, in on_tick\n'
           f'  File "{HOME / "AppData" / "x.py"}", line 2, in f\nValueError: boom')
    row = {"ts": f"{date.today()}T10:00:00", "level": "ERROR", "logger": "main", "module": "main", "func": "on_tick",
           "line": 10, "msg": f"틱 처리 실패 ({ROOT / 'config' / 'bot_settings.demo.json'})",
           "exc_type": "ValueError", "exc": exc}
    (log_dir / f"errors-{date.today()}.jsonl").write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")


def _no_local_path(text: str) -> bool:
    """JSON·repr 이스케이프(역슬래시 여러 개)와 / 구분자를 풀어도 이 PC 의 홈·프로젝트 경로가 없는지."""
    flat = re.sub(r"[\\/]+", "/", text).lower()
    return all(re.sub(r"[\\/]+", "/", str(p)).lower() not in flat for p in (HOME, ROOT))


def test_log_summary_and_report_hide_local_paths(client, tmp_path, monkeypatch):
    d = tmp_path / "logs"
    monkeypatch.setenv("LOG_DIR", str(d))
    _seed_crash(d)
    s = client.get("/api/log-summary")
    assert s.status_code == 200 and _no_local_path(s.text)
    exc = s.json()["errors"][0]["exc"]
    assert 'File "main.py", line 10' in exc and '"~' in exc
    r = client.post("/api/log-report")
    assert r.status_code == 200 and _no_local_path(r.text)
    assert r.json()["path"].endswith(".md") and (d / "reports").is_dir()


def test_settings_save_error_hides_local_path(client, monkeypatch):
    c = client.app.state.controller

    def locked(new):
        raise PermissionError(13, "Permission denied", str(ROOT / "config" / "bot_settings.demo.json"))

    monkeypatch.setattr(c, "update_settings", locked)
    body = client.get("/api/settings").json()["settings"]
    r = client.put("/api/settings", json=body)
    assert r.status_code == 500 and _no_local_path(r.text) and "bot_settings.demo.json" in r.json()["detail"]


def test_public_text_rewrites_project_and_home_paths():
    from dashboard.app import _public_text
    assert _public_text(f"{ROOT}\\logs\\demo\\x.md") == "logs\\demo\\x.md"
    assert _public_text(f"{str(ROOT).upper()}/main.py") == "main.py"  # 대소문자·구분자 달라도
    assert _public_text(str(ROOT)) == "."
    assert _public_text(f"{HOME}\\AppData\\Local\\Temp\\t") == "~\\AppData\\Local\\Temp\\t"
    assert _public_text("D:\\other\\file.txt") == "D:\\other\\file.txt"


def test_path_re_matches_windows_and_posix_paths_whole():
    """경로 패턴은 OS 와 상관없이 경로 전체만 잡는다 (POSIX 는 맨 앞 '/' 포함, 다른 이름의 일부는 제외)."""
    from pathlib import PurePosixPath, PureWindowsPath

    from dashboard.app import _path_re
    win = re.compile(_path_re(PureWindowsPath("C:\\Users\\kim")), re.IGNORECASE)
    assert win.sub("~", "C:/Users/kim/AppData") == "~/AppData"
    posix = re.compile(_path_re(PurePosixPath("/root")) + r"(?![\w.-])")
    assert posix.sub("~", "/root/x") == "~/x"
    assert posix.sub("~", "/tmp/pytest-of-root/x") == "/tmp/pytest-of-root/x"  # 다른 이름의 일부는 그대로
    assert posix.sub("~", "/srv/root/x") == "/srv/root/x"  # 다른 경로 한가운데도 그대로


def test_security_headers(client):
    for path in ("/", "/static/app.js", "/api/status"):
        h = client.get(path).headers
        assert h["x-content-type-options"] == "nosniff" and h["x-frame-options"] == "DENY", path
    csp = client.get("/").headers["content-security-policy"]
    assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert "connect-src 'self' http://127.0.0.1:8101" in csp  # 반대편 대시보드 /api/health 조회
    assert "content-security-policy" not in _without_client_header(client, "GET", "/api/docs").headers  # CDN 쓰는 문서


# =============================================================================
# .env 1회 주문 상한 최대치
# =============================================================================

@pytest.mark.parametrize("raw, ceiling", [
    ("", 1_000_000), ("500000", 500_000), ("500,000", 500_000), ("500_000", 500_000), ("500000원", 500_000),
    ("500000.0", 500_000), (" 300000 ", 300_000),
])
def test_order_ceiling_accepts_plain_amounts(monkeypatch, caplog, raw, ceiling):
    monkeypatch.setenv("MAX_ORDER_AMOUNT", raw)
    with caplog.at_level("WARNING"):
        assert profile.order_ceiling("real") == ceiling
    assert "MAX_ORDER_AMOUNT" not in caplog.text


@pytest.mark.parametrize("raw", ["5e5", "50만", "abc", "500000.5", "1,0,0"])
def test_order_ceiling_typo_falls_back_to_safe_cap_with_warning(monkeypatch, caplog, raw):
    profile._WARNED.clear()
    monkeypatch.setenv("MAX_ORDER_AMOUNT", raw)
    with caplog.at_level("WARNING"):
        assert profile.order_ceiling("real") == profile.REAL_DEFAULT_MAX_ORDER_AMOUNT  # 오타로 최대치가 오르지 않게
        assert profile.order_ceiling("real") == profile.REAL_DEFAULT_MAX_ORDER_AMOUNT
    assert caplog.text.count("MAX_ORDER_AMOUNT") == 1  # 2초 폴링마다 경고하지 않게 한 번만


@pytest.mark.parametrize("raw", ["0", "-5"])
def test_order_ceiling_zero_or_negative_means_default_with_warning(monkeypatch, caplog, raw):
    profile._WARNED.clear()
    monkeypatch.setenv("MAX_ORDER_AMOUNT", raw)
    with caplog.at_level("WARNING"):
        assert profile.order_ceiling("real") == profile.REAL_DEFAULT_ORDER_CEILING
    assert "MAX_ORDER_AMOUNT" in caplog.text
    assert profile.order_ceiling("demo") == 0  # 모의는 제한 없음
