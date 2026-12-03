"""
KIS 통신 계층 (2026-10-18 점검 2단계)

- 조회(GET)는 연결 하나를 다시 쓴다 (매 요청 DNS·TCP·TLS 를 새로 하지 않음). 주문(POST)은 매번 새 연결 -
  오래 쉬던 연결이 끊겨 주문 결과가 애매해지지 않게. 연결 타임아웃은 짧게, 응답 타임아웃과 따로.
- 네트워크가 끊기면 첫 실패 몇 건만 자세히 남기고 '연결 끊김' 상태로 바꿔 1분마다 요약하며, 복구 때 한 줄을 남긴다
  (10/15 하루 errors·bot 파일 각 15MB 가 거의 실패 줄이었다). 로그 분석은 요약의 ×N 을 그대로 센다.
- 종목별 폴링은 실패가 이어지면 간격을 늘린다(최대 5배). 세션은 연결 끊김·프로그램 정지(PC 대기)를 이벤트·경고 칩으로.
- 계좌 원장 한도(EGW00215) 대기는 계좌 계열 호출에만 (시세 조회를 함께 멈추지 않음).
- 잔고 조회가 실패하면 줄 서서 기다리던 호출도 같은 실패를 받는다 (줄마다 다시 조회하며 시간을 쌓지 않게).
- 토큰 강제 재발급은 저장된 토큰을 쓰지 않는다. 실패 로그의 계좌번호(CANO)는 가린다.
- 세션 동안 Windows 대기를 막는다 (KEEP_AWAKE, 기본 켬).
"""

import asyncio
import http.server
import json
import re
import socketserver
import threading
import time
from datetime import date, datetime

import pytest
import requests
from urllib3.exceptions import ConnectTimeoutError, MaxRetryError, NameResolutionError, NewConnectionError

import main
from strategy_builder.core import data_fetcher
from strategy_builder.core import websocket_manager as wsm
from strategy_builder.runtime import BOT_STATE
from strategy_builder.runtime import log_analysis as la
from strategy_builder.runtime import session_watch as sw
from tests.conftest import FakeResp, HttpResp
from tests.test_integration_session import _events, _run_session, session  # noqa: F401 (fixture)
from tests.test_kis_auth_full import _REAL_SLEEP, OK_BODY, _token_body, ka  # noqa: F401 (fixture)

QUOTE = "/uapi/domestic-stock/v1/quotations/inquire-asking-price-exp-ccn"
BALANCE = "/uapi/domestic-stock/v1/trading/inquire-balance"


def _dns_error():
    return requests.exceptions.ConnectionError(MaxRetryError(None, QUOTE, reason=NameResolutionError(
        "openapi.koreainvestment.com", None, OSError(11001, "getaddrinfo failed"))))


# =============================================================================
# 연결 재사용 (실제 로컬 HTTP 서버)
# =============================================================================

@pytest.fixture
def local_server():
    """요청마다 클라이언트 포트(=연결)를 기록하는 로컬 HTTP/1.1 서버 (keep-alive)."""
    ports: list = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _ok(self):
            body = json.dumps(OK_BODY).encode()
            ports.append(self.client_address[1])
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802 (http.server 규약)
            self._ok()

        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self._ok()

        def log_message(self, *args):
            pass

    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", ports
    srv.shutdown()
    srv.server_close()


def test_queries_reuse_one_connection_but_orders_do_not(real_ka, local_server):
    url, ports = local_server
    for _ in range(3):
        assert real_ka._http_get(url + "/q", headers={}, params={}, timeout=(3, 5)).status_code == 200
    for _ in range(2):
        assert real_ka._http_post(url + "/o", headers={}, data="{}", timeout=(3, 5)).status_code == 200
    assert len(set(ports[:3])) == 1  # 조회: 한 연결을 다시 쓴다
    assert len(set(ports[3:])) == 2  # 주문: 매번 새 연결


def test_requests_use_short_connect_timeout(ka, monkeypatch):  # noqa: F811
    seen = {}
    monkeypatch.setattr(ka, "_http_get", lambda url, **k: seen.update(k) or HttpResp(200, OK_BODY))
    assert ka._url_fetch(QUOTE, "FHKST01010200", "", {}).isOK()
    connect, read = seen["timeout"]
    assert connect < read and connect <= 5  # 인터넷이 끊기면 10초가 아니라 몇 초 안에 실패로 안다


# =============================================================================
# 느린 요청·멈춤 감시 기록 (3초 넘는 틱 공백의 원인 구분)
# =============================================================================

def _delay_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("KIS 요청 지연")]


def test_slow_response_is_logged_with_path_and_seconds(ka, monkeypatch, caplog):  # noqa: F811
    def slow_get(url, **k):
        _REAL_SLEEP(0.12)
        return HttpResp(200, OK_BODY)

    monkeypatch.setattr(ka, "_SLOW_REQUEST_SEC", 0.05)
    monkeypatch.setattr(ka, "_http_get", slow_get)
    with caplog.at_level("WARNING"):
        assert ka._url_fetch(QUOTE, "FHKST01010200", "", {}).isOK()
    lines = _delay_lines(caplog)
    assert len(lines) == 1 and QUOTE in lines[0]
    assert re.search(r"응답 \d+\.\d초 · 순서 대기 \d+\.\d초", lines[0])
    # 보고서의 KIS 실패 표에는 세지 않는다 (로그 문구 계약)
    assert not any(p.search(lines[0]) for p in (la._RE_RATE, la._RE_REQ_FAIL, la._RE_HTTP))


def test_long_wait_for_call_slot_is_logged(ka, monkeypatch, caplog):  # noqa: F811
    monkeypatch.setattr(ka, "_SLOW_REQUEST_SEC", 0.05)
    monkeypatch.setattr(ka.time, "sleep", _REAL_SLEEP)  # real_ka 가 무력화한 대기를 되돌린다 (잠금 안 대기가 실제로 걸리게)
    # 앞선 재시도가 다음 호출 시각을 뒤로 밀어 둔 상태 - 응답은 바로 와도 순서를 기다린 몫이 공백이 된다
    monkeypatch.setattr(ka, "_last_api_call_time", time.monotonic() + 0.12)
    monkeypatch.setattr(ka, "_http_get", lambda url, **k: HttpResp(200, OK_BODY))
    with caplog.at_level("WARNING"):
        assert ka._url_fetch(QUOTE, "FHKST01010200", "", {}).isOK()
    assert len(_delay_lines(caplog)) == 1


def test_fast_request_logs_no_delay(ka, monkeypatch, caplog):  # noqa: F811
    monkeypatch.setattr(ka, "_http_get", lambda url, **k: HttpResp(200, OK_BODY))
    with caplog.at_level("WARNING"):
        assert ka._url_fetch(QUOTE, "FHKST01010200", "", {}).isOK()
    assert _delay_lines(caplog) == []


def _stall_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("멈춤 감시 지연")]


def test_stall_is_logged_without_event(caplog):
    with caplog.at_level("WARNING"):
        assert sw.watch_pause(1000.0, 1004.5) == 1004.5
    assert [r.getMessage() for r in caplog.records] == [
        "멈춤 감시 지연 4.5초 (평소 1초) - 그동안 프로그램·PC 가 멈춤 (KIS 응답 대기와 무관)"]
    assert not any("멈춰 있었습니다" in e["message"] for e in BOT_STATE.snapshot()["events"])


def test_normal_heartbeat_gap_is_not_logged(caplog):
    with caplog.at_level("WARNING"):
        assert sw.watch_pause(1000.0, 1002.5) == 1002.5
    assert caplog.records == []


def _watch_while(blocker, monkeypatch):
    """멈춤 감시를 짧게(0.02초 - Windows 시계 해상도 위) 돌리는 동안 blocker 를 기다리고, 멈춘 감시 작업을 돌려준다."""
    monkeypatch.setattr(sw, "HEARTBEAT_SEC", 0.02)
    monkeypatch.setattr(sw, "STALL_LOG_SEC", 0.15)

    async def run():
        task = sw.start_pause_watch()
        await asyncio.sleep(0.05)
        await blocker()
        await asyncio.sleep(0.05)
        sw.stop_pause_watch(task)
        await asyncio.sleep(0.01)
        return task

    return asyncio.run(run())


def test_pause_watch_logs_when_event_loop_is_blocked(monkeypatch, caplog):
    async def block_loop():
        _REAL_SLEEP(0.4)  # 이벤트 루프 자체가 멈춤 (프로그램·PC 쪽)

    with caplog.at_level("WARNING"):
        task = _watch_while(block_loop, monkeypatch)
    assert len(_stall_lines(caplog)) == 1
    assert task.get_name() == sw.PAUSE_WATCH_TASK and task.cancelled()


def test_pause_watch_ignores_slow_calls_in_threads(monkeypatch, caplog):
    async def slow_kis_call():
        await asyncio.to_thread(_REAL_SLEEP, 0.4)  # 잔고 조회 같은 느린 KIS 호출 - 이벤트 루프는 돈다

    with caplog.at_level("WARNING"):
        _watch_while(slow_kis_call, monkeypatch)
    assert _stall_lines(caplog) == []


def test_pause_watch_survives_an_error(monkeypatch, caplog):
    calls = []

    def flaky(last, now):
        calls.append(now)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return now

    async def idle():
        await asyncio.sleep(0.05)

    monkeypatch.setattr(sw, "watch_pause", flaky)
    with caplog.at_level("ERROR"):
        task = _watch_while(idle, monkeypatch)
    assert len(calls) >= 2 and task.cancelled()  # 예외 뒤에도 계속 잰다
    assert any(r.getMessage() == "멈춤 감시 예외" for r in caplog.records)


def test_stop_pause_watch_accepts_none():
    sw.stop_pause_watch(None)  # 세션이 감시를 띄우기 전에 끝난 경우


def test_slow_kill_switch_check_is_not_logged_as_stall(session, monkeypatch, caplog):  # noqa: F811
    # 2026-11-10 실전: '세션 루프 지연' 33줄 중 31줄이 잔고·예수금 조회 지연과 겹쳤다 - 세션 루프가 킬 스위치의
    # KIS 조회를 기다린 시간이 멈춤처럼 보였다. 멈춤 감시는 그 루프와 따로 돈다.
    monkeypatch.setattr(sw, "STALL_LOG_SEC", 0.15)
    orig = main.KillSwitch.check
    slowed = []

    def slow_check(self, *a, **k):
        if not slowed:
            slowed.append(1)
            _REAL_SLEEP(0.4)
        return orig(self, *a, **k)

    monkeypatch.setattr(main.KillSwitch, "check", slow_check)
    session({"069500": [110_000] * 100})
    with caplog.at_level("WARNING"):
        assert asyncio.run(_run_session()) == "market_closed"
    assert slowed and _stall_lines(caplog) == []
    assert not any("세션 루프 지연" in r.getMessage() for r in caplog.records)


def test_session_stops_pause_watch_at_end(session):  # noqa: F811
    session({"069500": [110_000] * 20})

    async def run():
        reason = await _run_session()
        await asyncio.sleep(0.01)
        return reason, [t for t in asyncio.all_tasks() if t.get_name() == sw.PAUSE_WATCH_TASK]

    assert asyncio.run(run()) == ("market_closed", [])


def test_long_pause_is_reported_once_not_as_lag(caplog):
    with caplog.at_level("WARNING"):
        sw.watch_pause(1000.0, 1045.0)
    assert [r.getMessage()[:9] for r in caplog.records] == ["프로그램이 45초"]


# =============================================================================
# 연결 끊김: 로그 요약·상태
# =============================================================================

def test_outage_logs_first_failures_then_summaries_then_recovery(ka, monkeypatch, caplog):  # noqa: F811
    now = [1000.0]
    monkeypatch.setattr(ka._net, "_clock", lambda: now[0])

    def dns_fail(url, **k):
        raise _dns_error()

    monkeypatch.setattr(ka, "_http_get", dns_fail)
    with caplog.at_level("WARNING"):
        for _ in range(10):
            ka._url_fetch(QUOTE, "FHKST01010200", "", {})
            now[0] += 1
        status = ka.net_status()
        assert status["down"] is True and status["cause"] == "dns" and status["fails"] == 10
        now[0] += 60
        ka._url_fetch(QUOTE, "FHKST01010200", "", {})  # 1분이 지난 뒤 실패 → 요약 한 줄
        monkeypatch.setattr(ka, "_http_get", lambda url, **k: HttpResp(200, OK_BODY))
        assert ka._url_fetch(QUOTE, "FHKST01010200", "", {}).isOK()  # 복구
    msgs = [r.getMessage() for r in caplog.records]
    full = [m for m in msgs if m.startswith("KIS 요청 실패") and "×" not in m]
    assert len(full) == 3 and all("(dns)" in m for m in full)
    assert sum(m.startswith("KIS 연결 끊김") for m in msgs) == 1
    summary = [m for m in msgs if "×" in m]
    assert summary == [f"KIS 요청 실패 {QUOTE} | ConnectionError ×8 (dns, 최근 68초)"]
    assert sum(m.startswith("KIS 연결 복구") for m in msgs) == 1
    assert ka.net_status()["down"] is False


def _conn_error(reason):
    return requests.exceptions.ConnectionError(MaxRetryError(None, QUOTE, reason=reason))


@pytest.mark.parametrize("exc, cause", [
    (_dns_error(), "dns"),
    (_conn_error(NewConnectionError(None, "[WinError 10061] 대상 컴퓨터에서 연결을 거부했으므로")), "refused"),
    (_conn_error(ConnectTimeoutError(None, "connect timeout")), "connect_timeout"),
    (requests.exceptions.ConnectTimeout("connect timeout"), "connect_timeout"),
    (requests.exceptions.ReadTimeout("read timeout"), "read_timeout"),
    (requests.exceptions.SSLError("bad handshake"), "ssl"),
    (requests.exceptions.ConnectionError("Connection aborted. RemoteDisconnected"), "reset"),
    (requests.exceptions.ConnectionError(), "reset"),
    (requests.exceptions.TooManyRedirects("loop"), "other"),
])
def test_failure_cause_names(ka, exc, cause):  # noqa: F811
    assert ka._failure_cause(exc) == cause


def test_isolated_failures_recover_quietly(ka, monkeypatch, caplog):  # noqa: F811
    def reset(url, **k):
        raise requests.exceptions.ConnectionError("Connection aborted.")

    monkeypatch.setattr(ka, "_http_get", reset)
    with caplog.at_level("WARNING"):
        ka._url_fetch(QUOTE, "FHKST01010200", "", {})  # 한 번 끊김 - '연결 끊김' 상태까지는 아님
        monkeypatch.setattr(ka, "_http_get", lambda url, **k: HttpResp(200, OK_BODY))
        assert ka._url_fetch(QUOTE, "FHKST01010200", "", {}).isOK()
    assert ka.net_status() == {"down": False, "since": None, "cause": None, "fails": 0,
                               "last_error": "ConnectionError: Connection aborted."}
    assert not any(r.getMessage().startswith(("KIS 연결 끊김", "KIS 연결 복구")) for r in caplog.records)


def test_failure_log_masks_account_number(ka, monkeypatch, caplog):  # noqa: F811
    def fail(url, **k):
        raise requests.exceptions.ConnectionError(
            f"Max retries exceeded with url: {BALANCE}?CANO=12345678&ACNT_PRDT_CD=01&AFHR_FLPR_YN=N")

    monkeypatch.setattr(ka, "_http_get", fail)
    with caplog.at_level("ERROR"):
        ka._url_fetch(BALANCE, "TTTC8434R", "", {})
    assert "12345678" not in caplog.text and "CANO=****" in caplog.text and "ACNT_PRDT_CD=**" in caplog.text


def test_log_analysis_counts_summaries_and_points_to_pc_network(tmp_path):
    rows = [
        {"ts": f"{date.today()}T13:40:00", "level": "ERROR", "logger": "root", "module": "kis_auth", "func": "_url_fetch",
         "line": 1, "msg": f"KIS 요청 실패 {QUOTE} | ConnectionError (dns): HTTPSConnectionPool(host='x')"},
        {"ts": f"{date.today()}T13:41:00", "level": "WARNING", "logger": "root", "module": "kis_auth", "func": "_url_fetch",
         "line": 2, "msg": f"KIS 요청 실패 {QUOTE} | ConnectionError ×120 (dns, 최근 60초)"},
    ]
    (tmp_path / f"errors-{date.today()}.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                                                           encoding="utf-8")
    r = la.analyze(tmp_path, days=1)
    assert r["api"][QUOTE]["request_failed:ConnectionError"] == 121
    assert any("PC" in s and "절전" in s for s in r["suggestions"])


def test_orderbook_network_failure_is_not_logged_twice(fake_ka, caplog):
    class NetError(FakeResp):
        sent = None  # 네트워크 실패 (kis_auth 가 이미 남김)

    fake_ka._state["responder"] = lambda url, tr, params: NetError(ok=False, msg_cd="0", msg1="timeout")
    with caplog.at_level("WARNING", logger="strategy_builder.core.data_fetcher"):
        assert data_fetcher.get_orderbook("069500", "demo") == {}
    assert "호가 조회 실패" not in caplog.text
    fake_ka._state["responder"] = lambda url, tr, params: FakeResp(ok=False, msg_cd="EGW00201", msg1="초당 거래건수 초과")
    with caplog.at_level("WARNING", logger="strategy_builder.core.data_fetcher"):
        assert data_fetcher.get_orderbook("069500", "demo") == {}
    assert "호가 조회 실패: 069500 [EGW00201] 초당 거래건수 초과" in caplog.text


def test_orderbook_uses_short_rate_retry(fake_ka):
    fake_ka._state["responder"] = lambda url, tr, params: FakeResp(ok=False, msg_cd="EGW00201", msg1="초당")
    data_fetcher.get_orderbook("069500", "demo")
    assert fake_ka._state["calls"][-1]["rate"] == (data_fetcher._ORDERBOOK_RATE_RETRIES,
                                                   data_fetcher._ORDERBOOK_RATE_BACKOFF_SEC) == (1, 0.3)


# =============================================================================
# 폴링 간격·원장 한도·잔고 실패 공유
# =============================================================================

def test_poll_wait_grows_on_failures_and_is_capped():
    waits = [wsm.poll_wait(1.0, n) for n in range(7)]
    assert waits == [1.0, 1.0, 2.0, 4.0, 5.0, 5.0, 5.0]  # 0·1회 실패는 평소 주기, 이후 두 배씩 최대 5배


def test_polling_loop_backs_off_and_resets(monkeypatch):
    answers = [{}, {}, {}] + [{"current_price": 41000}]
    monkeypatch.setattr(data_fetcher, "get_orderbook", lambda code, env: answers.pop(0) if answers else {})
    asked = []
    real_sleep = asyncio.sleep

    async def fake_sleep(delay):
        asked.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(wsm.asyncio, "sleep", fake_sleep)

    class Sink:
        async def send_json(self, data):
            pass

    async def run():
        mgr = wsm.OrderbookWebSocketManager(poll_interval=1.0)
        await mgr.start()
        await mgr.subscribe_orderbook("069500", Sink())
        while len(asked) < 5:
            await real_sleep(0)
        await mgr.stop()

    asyncio.run(run())
    # 실패 1·2·3 → 1·2·4초, 성공하면 다시 1초 (그 뒤 실패 1회도 1초). 조회에 걸린 시간만큼 빼므로 근사 비교
    assert asked[:5] == pytest.approx([1.0, 2.0, 4.0, 1.0, 1.0], abs=0.05)


def test_ledger_limit_backoff_does_not_hold_quotes(ka, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ka, "_RATE_LIMIT_RETRIES", 1)
    slept = []
    monkeypatch.setattr(ka.time, "sleep", slept.append)
    body = {"rt_cd": "1", "msg_cd": "EGW00215", "msg1": "초당 거래건수를 초과하였습니다."}
    responses = [HttpResp(500, body), HttpResp(200, OK_BODY)]
    monkeypatch.setattr(ka, "_http_get", lambda url, **k: responses.pop(0) if responses else HttpResp(200, OK_BODY))

    assert ka._url_fetch(BALANCE, "TTTC8434R", "", {}).isOK()
    assert ka._last_api_call_time <= time.monotonic() + 0.01  # 전역 다음 호출 시각은 미루지 않는다
    slept.clear()
    assert ka._url_fetch(QUOTE, "FHKST01010200", "", {}).isOK()
    assert not [s for s in slept if s >= 0.5]  # 시세 조회는 기다리지 않음
    assert ka._url_fetch(BALANCE, "TTTC8434R", "", {}).isOK()
    assert [s for s in slept if s >= 0.5]  # 계좌 조회는 원장 한도가 풀릴 때까지 기다린다


LEDGER_LIMIT = {"rt_cd": "1", "msg_cd": "EGW00215", "msg1": "원장에서 허용 가능한 초당 거래건수를 초과하였습니다."}
CCLD = "/uapi/domestic-stock/v1/trading/inquire-daily-ccld"


def _ledger_warnings(caplog) -> list:
    return [r.getMessage() for r in caplog.records if "EGW00215" in r.getMessage()]


def test_ledger_limit_warning_names_previous_ledger_call(ka, monkeypatch, caplog):  # noqa: F811
    # 원장 한도(EGW00215) 원인 진단(2026-10-21): 잔고 조회끼리는 1초 간격인데도 거부된다 - 직전 원장 호출을 남긴다
    monkeypatch.setattr(ka, "_RATE_LIMIT_RETRIES", 2)
    monkeypatch.setattr(ka, "_ledger_calls", ka.deque(maxlen=ka._LEDGER_TRACE_MAX))
    monkeypatch.setattr(ka.time, "sleep", lambda s: None)
    responses = [HttpResp(200, OK_BODY), HttpResp(200, OK_BODY), HttpResp(500, LEDGER_LIMIT),
                 HttpResp(500, LEDGER_LIMIT), HttpResp(200, OK_BODY)]
    monkeypatch.setattr(ka, "_http_get", lambda url, **k: responses.pop(0))

    with caplog.at_level("WARNING"):
        assert ka._url_fetch(CCLD, "TTTC0081R", "", {}).isOK()
        assert ka._url_fetch(QUOTE, "FHKST01010200", "", {}).isOK()  # 시세 조회는 원장 호출로 세지 않는다
        assert ka._url_fetch(BALANCE, "TTTC8434R", "", {}).isOK()
    first, second = _ledger_warnings(caplog)
    assert first.startswith(f"KIS 초당 호출 초과(EGW00215) {BALANCE} - 1.0s 후 재시도 1/2 | 직전 원장 호출 ")
    assert "inquire-daily-ccld" in first and first.endswith("초 전 (3초 안 1건)")
    assert "inquire-balance(이 요청 이전 시도)" in second and second.endswith("(3초 안 2건)")
    assert la._RE_RATE.search(first).group("url") == BALANCE  # 보고서 엔드포인트 집계는 그대로
    trace = la._RE_LEDGER_TRACE.search(first)  # 보고서의 원장 한도 진단 집계 (문구 계약)
    assert trace.group("path") == "inquire-daily-ccld" and trace.group("n") == "1"
    assert la._RE_LEDGER_TRACE.search(second) is None  # 재시도는 세지 않는다


def test_ledger_limit_warning_without_recent_ledger_call(ka, monkeypatch, caplog):  # noqa: F811
    monkeypatch.setattr(ka, "_RATE_LIMIT_RETRIES", 1)
    monkeypatch.setattr(ka.time, "sleep", lambda s: None)
    responses = [HttpResp(500, LEDGER_LIMIT), HttpResp(200, OK_BODY)] * 2
    monkeypatch.setattr(ka, "_http_get", lambda url, **k: responses.pop(0))

    monkeypatch.setattr(ka, "_ledger_calls", ka.deque(maxlen=ka._LEDGER_TRACE_MAX))
    with caplog.at_level("WARNING"):
        assert ka._url_fetch(BALANCE, "TTTC8434R", "", {}).isOK()
    assert _ledger_warnings(caplog)[0].endswith("재시도 1/1 | 직전 원장 호출 없음")
    trace = la._RE_LEDGER_TRACE.search(_ledger_warnings(caplog)[0])
    assert trace and trace.group("path") is None and trace.group("n") is None

    caplog.clear()  # 3초보다 오래전 호출은 직전 호출로만 적고 건수에는 넣지 않는다
    monkeypatch.setattr(ka, "_ledger_calls", ka.deque([(time.monotonic() - 10, CCLD)], maxlen=ka._LEDGER_TRACE_MAX))
    with caplog.at_level("WARNING"):
        assert ka._url_fetch(BALANCE, "TTTC8434R", "", {}).isOK()
    msg = _ledger_warnings(caplog)[0]
    assert "| 직전 원장 호출 inquire-daily-ccld 10." in msg and msg.endswith("초 전 (3초 안 0건)")
    assert la._RE_LEDGER_TRACE.search(msg).group("n") == "0"


def test_balance_failure_is_shared_with_waiting_callers(monkeypatch):
    data_fetcher.clear_balance_cache()
    calls, started = [], threading.Event()

    def fetch(env):
        calls.append(1)
        started.set()
        time.sleep(0.3)
        return None

    monkeypatch.setattr(data_fetcher, "_fetch_balance_raw", fetch)
    out = {}
    t1 = threading.Thread(target=lambda: out.update(a=data_fetcher.get_holdings_checked("demo", fresh=True)))
    t1.start()
    assert started.wait(2)
    t2 = threading.Thread(target=lambda: out.update(b=data_fetcher.get_holdings_checked("demo", fresh=True)))
    t2.start()
    t1.join(5)
    t2.join(5)
    assert out == {"a": None, "b": None} and len(calls) == 1  # 줄 서 있던 호출은 같은 실패를 받는다
    assert data_fetcher.get_holdings_checked("demo", fresh=True) is None and len(calls) == 2  # 실패 뒤 새 요청은 다시 조회


# =============================================================================
# 토큰 강제 재발급
# =============================================================================

def test_forced_reauth_ignores_cached_token(ka, monkeypatch):  # noqa: F811
    body, exp = _token_body("NEWTOK")
    ka.save_token("CACHED", exp.strftime("%Y-%m-%d %H:%M:%S"), "prod")
    assert ka.auth("prod") and ka._base_headers["authorization"] == "Bearer CACHED"
    posts = []
    monkeypatch.setattr(ka.requests, "post", lambda url, **k: posts.append(url) or HttpResp(200, body))
    ka.reAuth(force=True)  # 만료·무효 토큰 응답을 받았을 때: 파일의 같은 토큰을 다시 쓰지 않는다
    assert len(posts) == 1 and ka._base_headers["authorization"] == "Bearer NEWTOK"


# =============================================================================
# 세션: 연결 끊김·프로그램 정지 표시, 대기 방지
# =============================================================================

def test_session_shows_network_outage_alert_and_recovery(session, monkeypatch):  # noqa: F811
    status = {"down": False, "since": None, "cause": None, "fails": 0}
    monkeypatch.setattr(main.ka, "net_status", lambda: dict(status))
    broker = session({"069500": [110_000] * 300})
    seen_alert = []

    def flip(code, idx):
        if idx == 50:
            status.update(down=True, since="2026-10-15T13:40:05", cause="dns", fails=40)
        if idx == 200:
            seen_alert.append(any(a["key"] == "network" for a in BOT_STATE.snapshot()["alerts"]))
            status.update(down=False, since=None, cause=None, fails=0)

    broker.on_tick = flip
    assert asyncio.run(_run_session()) == "market_closed"
    msgs = [e["message"] for e in _events() if e["kind"] == "system"]
    down = [m for m in msgs if m.startswith("KIS 연결 끊김")]
    assert len(down) == 1 and "PC 네트워크" in down[0] and "13:40:05부터" in down[0]  # 끊긴 동안 한 번만
    assert sum(m.startswith("KIS 연결 복구") for m in msgs) == 1
    assert seen_alert == [True] and not any(a["key"] == "network" for a in BOT_STATE.snapshot()["alerts"])


def test_network_alert_for_unknown_cause():
    # 끊긴 시각을 모르면 기다리지 않고 바로 알린다
    BOT_STATE.reset()
    assert sw.watch_network(False, {"down": True, "since": None, "cause": "other", "fails": 3}) is True
    alert = next(a for a in BOT_STATE.snapshot()["alerts"] if a["key"] == "network")
    assert alert["level"] == "critical" and "네트워크 확인" in alert["message"] and "부터" not in alert["message"]
    up = {"down": False, "since": None, "cause": None, "fails": 0}
    assert sw.watch_network(True, up) is False
    assert not any(a["key"] == "network" for a in BOT_STATE.snapshot()["alerts"])
    assert sw.watch_network(False, up) is False  # 알린 끊김이 없으면 복구도 남기지 않는다
    assert sum(e["message"].startswith("KIS 연결 복구") for e in BOT_STATE.snapshot()["events"]) == 1


def test_short_network_blip_shows_chip_without_event(monkeypatch):
    # 2026-10-28 실전: 끊김 455번 중 326번이 10초 안에 복구 - 끊길 때마다 이벤트·알림(문구의 시각 때문에 10분 1회에도 안 걸림)
    BOT_STATE.reset()
    wall = [datetime(2026, 10, 28, 11, 0, 5).timestamp()]
    monkeypatch.setattr(sw, "wall_now", lambda: wall[0])
    down = {"down": True, "since": "2026-10-28T11:00:00", "cause": "read_timeout", "fails": 3}
    up = {"down": False, "since": None, "cause": None, "fails": 0}

    def net_events():
        return sorted(e["message"] for e in BOT_STATE.snapshot()["events"] if e["message"].startswith("KIS 연결"))

    assert sw.watch_network(False, down) is False  # 5초째: 칩만
    assert any(a["key"] == "network" for a in BOT_STATE.snapshot()["alerts"])
    assert sw.watch_network(False, up) is False  # 10초 안에 복구: 칩을 내리고 이벤트 없음
    assert not any(a["key"] == "network" for a in BOT_STATE.snapshot()["alerts"]) and net_events() == []
    wall[0] += sw.NET_EVENT_MIN_SEC  # 같은 끊김이 NET_EVENT_MIN_SEC 넘게 이어지면 그때 한 번
    assert sw.watch_network(False, down) is True and sw.watch_network(True, down) is True
    assert sw.watch_network(True, up) is False
    msgs = net_events()
    assert [m.split(" (")[0].split(" - ")[0] for m in msgs] == ["KIS 연결 끊김", "KIS 연결 복구"]
    assert "11:00:00부터" in msgs[0]


def test_long_pause_is_reported_as_possible_standby(session, monkeypatch):  # noqa: F811
    wall = [1000.0]
    monkeypatch.setattr(sw, "wall_now", lambda: wall[0])
    broker = session({"069500": [110_000] * 100})
    broker.on_tick = lambda code, idx: wall.__setitem__(0, wall[0] + (600 if idx == 50 else 0.01))
    assert asyncio.run(_run_session()) == "market_closed"
    assert any("10분 멈춰 있었습니다" in e["message"] and "대기" in e["message"] for e in _events() if e["kind"] == "system")


def test_short_pause_is_reported_in_seconds():
    assert sw.watch_pause(1000.0, 1045.0) == 1045.0
    assert sw.watch_pause(1040.0, 1045.0) == 1045.0  # 30초 미만은 평소 지연
    msgs = [e["message"] for e in BOT_STATE.snapshot()["events"] if e["kind"] == "system"]
    assert [m for m in msgs if "멈춰 있었습니다" in m] == [
        "프로그램이 45초 멈춰 있었습니다 (PC 대기·절전 의심) - 그동안 시세·주문 없음"]


def _power_alert():
    return next((a for a in BOT_STATE.snapshot()["alerts"] if a["key"] == "power"), None)


def _power_events():
    return [e["message"] for e in _events() if e["kind"] == "system" and e["message"].startswith("전원:")]


# 2026-10-22: 충전기가 빠지고 40초~1분 뒤 Wi-Fi 가 끊겼다 (10/16·19·21·22) - 장중에 바로 알린다
def test_power_watch_alerts_on_battery_and_clears_on_ac():
    assert sw.watch_power(None, None) is None and _power_alert() is None  # 모름 (Windows 아님·조회 실패)
    assert sw.watch_power(None, {"on_battery": False, "percent": 90}) is False and _power_events() == []
    assert sw.watch_power(False, {"on_battery": True, "percent": 55}) is True
    alert = _power_alert()
    assert alert["level"] == "warning" and "잔량 55%" in alert["message"] and "충전기를 연결" in alert["message"]
    assert sw.watch_power(True, {"on_battery": True, "percent": 20}) is True  # 칩만 갱신, 이벤트는 바뀔 때만
    assert _power_alert()["level"] == "critical" and "잔량 20%" in _power_alert()["message"]
    assert sw.watch_power(True, None) is True and _power_alert() is not None  # 조회 실패는 상태를 바꾸지 않는다
    assert sw.watch_power(True, {"on_battery": False, "percent": 21}) is False and _power_alert() is None
    assert _power_events() == [
        "전원: 배터리로 동작 중 (잔량 55%) - 충전기를 연결하세요 (배터리일 때 Wi-Fi 가 자주 끊깁니다)",
        "전원: 충전기 연결 - 배터리 경고를 내립니다"]
    assert sw.watch_power(None, {"on_battery": True, "percent": None}) is True  # 배터리로 세션 시작 - 바로 알린다
    assert _power_events()[-1] == "전원: 배터리로 동작 중 - 충전기를 연결하세요 (배터리일 때 Wi-Fi 가 자주 끊깁니다)"


def test_session_warns_when_pc_switches_to_battery(session, monkeypatch):  # noqa: F811
    status = {"on_battery": False, "percent": 80}
    monkeypatch.setattr(main, "power_status", lambda: dict(status))
    broker = session({"069500": [110_000] * 300})
    seen_alert = []

    def flip(code, idx):
        if idx == 50:
            status.update(on_battery=True, percent=79)
        if idx == 200:
            seen_alert.append(_power_alert() is not None)

    broker.on_tick = flip
    assert asyncio.run(_run_session()) == "market_closed"
    assert _power_events() == ["전원: 배터리로 동작 중 (잔량 79%) - 충전기를 연결하세요 (배터리일 때 Wi-Fi 가 자주 끊깁니다)"]
    assert seen_alert == [True] and _power_alert() is None  # 세션이 끝나면 칩을 내린다


def test_session_keeps_pc_awake_only_while_running(session, monkeypatch):  # noqa: F811
    calls = []
    monkeypatch.setattr(main, "keep_awake", lambda on: calls.append(on) or True)
    session({"069500": [110_000] * 5})
    assert asyncio.run(_run_session()) == "market_closed"
    assert calls == [True, False]


def test_keep_awake_uses_execution_state_on_windows(monkeypatch):
    from strategy_builder.runtime import keep_awake as kw
    flags = []

    class Kernel32:
        def SetThreadExecutionState(self, value):  # noqa: N802 (Win32 이름)
            flags.append(value)
            return 1

    monkeypatch.setattr(kw, "_IS_WINDOWS", True)
    monkeypatch.setattr(kw, "_kernel32", lambda: Kernel32())
    monkeypatch.setenv("KEEP_AWAKE", "1")
    assert kw.keep_awake(True) is True and kw.keep_awake(False) is True
    assert flags == [kw.ES_CONTINUOUS | kw.ES_SYSTEM_REQUIRED | kw.ES_DISPLAY_REQUIRED, kw.ES_CONTINUOUS]
    monkeypatch.setenv("KEEP_AWAKE", "0")
    assert kw.keep_awake(True) is False and len(flags) == 2  # 끄면 부르지 않음
    monkeypatch.setenv("KEEP_AWAKE", "1")
    monkeypatch.setattr(kw, "_IS_WINDOWS", False)
    assert kw.keep_awake(True) is False and len(flags) == 2  # Windows 가 아니면 아무것도 안 함


def test_keep_awake_failure_does_not_raise(monkeypatch, caplog):
    from strategy_builder.runtime import keep_awake as kw

    def no_windll():
        raise AttributeError("module 'ctypes' has no attribute 'windll'")

    class Refuses:
        def SetThreadExecutionState(self, value):  # noqa: N802 (Win32 이름)
            return 0  # Win32 실패

    monkeypatch.setattr(kw, "_IS_WINDOWS", True)
    monkeypatch.setenv("KEEP_AWAKE", "1")
    monkeypatch.setattr(kw, "_kernel32", no_windll)
    with caplog.at_level("WARNING"):
        assert kw.keep_awake(True) is False
    assert "PC 대기 방지 설정 실패" in caplog.text
    monkeypatch.setattr(kw, "_kernel32", lambda: Refuses())
    assert kw.keep_awake(True) is False


@pytest.mark.parametrize("ac,pct,ok,expected", [
    (1, 47, 1, {"on_battery": False, "percent": 47}),
    (0, 18, 1, {"on_battery": True, "percent": 18}),
    (0, 255, 1, {"on_battery": True, "percent": None}),  # 잔량 모름
    (255, 50, 1, None),  # 전원 연결 상태 모름
    (1, 50, 0, None),  # Win32 실패
])
def test_power_status_reads_system_power_status(monkeypatch, ac, pct, ok, expected):
    from strategy_builder.runtime import keep_awake as kw

    class Kernel32:
        def GetSystemPowerStatus(self, ref):  # noqa: N802 (Win32 이름)
            ref._obj.ACLineStatus, ref._obj.BatteryLifePercent = ac, pct  # byref 로 받은 구조체를 채운다
            return ok

    monkeypatch.setattr(kw, "_IS_WINDOWS", True)
    monkeypatch.setattr(kw, "_kernel32", lambda: Kernel32())
    monkeypatch.setenv("KEEP_AWAKE", "0")  # 대기 방지 설정과 무관하게 읽는다
    assert kw.power_status() == expected


def test_power_status_none_off_windows_or_without_windll(monkeypatch):
    from strategy_builder.runtime import keep_awake as kw
    assert kw.power_status() is None  # conftest 가 Windows 아님으로 둔다

    def no_windll():
        raise AttributeError("module 'ctypes' has no attribute 'windll'")

    monkeypatch.setattr(kw, "_IS_WINDOWS", True)
    monkeypatch.setattr(kw, "_kernel32", no_windll)
    assert kw.power_status() is None


@pytest.mark.skipif(not __import__("os").name == "nt", reason="Windows 전용 API")
def test_kernel32_exposes_execution_state():
    from strategy_builder.runtime import keep_awake as kw
    assert callable(kw._kernel32().SetThreadExecutionState)  # 부르지는 않는다 (테스트 프로세스 전원 상태를 바꾸지 않게)
    assert callable(kw._kernel32().GetSystemPowerStatus)
