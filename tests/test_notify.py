"""
외부 알림 - 디스코드 웹훅 (2026-10-18 점검 4단계)

사람이 조치해야 하는 일을 PC 앞에 없어도 알 수 있게 디스코드 채널로 보낸다.
- 무엇을: BOT_STATE 이벤트 중 kill_switch·error 전부 + add_event(..., notify=True) 로 고른 것
  (KIS 연결 끊김·복구, 프로그램 정지, 하루 손실 한도, 계좌 조건 매수 중지, 1회 주문 상한 변경, 장 마감 체결 대조).
- 봇을 막지 않는다: 큐에 넣고 전용 스레드가 보낸다. 같은 문구는 10분에 한 번. 큐가 차면 버리고 생략 수를 알린다.
- 실패: 네트워크·5xx 는 간격을 늘려 다시(복구 뒤 도착), 429 는 서버가 준 시간만큼, 그 밖 4xx 는 버리고 경고.
  웹훅 주소는 비밀 - 로그에 남기지 않는다.
- DISCORD_WEBHOOK_URL 이 없으면 아무것도 하지 않는다. 테스트는 실제 디스코드를 부르지 않는다.
"""

import asyncio
import threading
import time
from datetime import datetime

import pytest
import requests

import main
from strategy_builder.runtime import BOT_STATE
from strategy_builder.runtime import notify as nt
from tests.conftest import dashboard_client
from tests.test_integration_session import LONG, _run_session, session  # noqa: F401 (fixture)

URL = "https://discord.com/api/webhooks/123/SECRET-TOKEN"


class FakeHttp:
    """requests.Response 흉내 (상태 코드·JSON·헤더)."""

    def __init__(self, status_code, body=None, headers=None):
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class Post:
    """가짜 requests.post: 응답 차례(상태 코드 / (429, retry_after) / 예외)를 돌려주고 받은 본문을 모은다."""

    def __init__(self, *answers, default=204):
        self.answers = list(answers)
        self.default = default
        self.sent = []
        self.calls = 0
        self.gate = None

    def __call__(self, url, json=None, timeout=None):
        assert url == URL and timeout
        if self.gate is not None:
            self.gate.wait(5)
        self.calls += 1
        a = self.answers.pop(0) if self.answers else self.default
        if isinstance(a, Exception):
            raise a
        code, retry = a if isinstance(a, tuple) else (a, None)
        if 200 <= code < 300:
            self.sent.append(json)
        return FakeHttp(code, {"retry_after": retry} if retry is not None else None)


def _notifier(post, **kw):
    kw = {"send_gap_sec": 0, "first_retry_sec": 0.01, "max_retry_sec": 0.02, **kw}
    return nt.DiscordNotifier(URL, "모의투자", post=post, **kw)


def _wait(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.005)
    return False


@pytest.fixture(autouse=True)
def _clean():
    BOT_STATE.reset()
    yield
    nt.uninstall(0.5)
    BOT_STATE.set_notifier(None)
    BOT_STATE.reset()


# =============================================================================
# 켜기·무엇을 보내나
# =============================================================================

def test_disabled_without_webhook_url(monkeypatch, caplog):
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    assert nt.install("모의투자") is None and BOT_STATE.notifier is None
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "http://discord.com/api/webhooks/1/x")
    with caplog.at_level("WARNING"):
        assert nt.install("모의투자") is None
    assert "https" in caplog.text and "webhooks/1/x" not in caplog.text


def test_kill_switch_and_error_events_are_sent_others_only_when_flagged(monkeypatch):
    post = Post()
    monkeypatch.setattr(nt.requests, "post", post)
    monkeypatch.setattr(nt, "SEND_GAP_SEC", 0)
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", URL)
    assert nt.install("실전투자") is not None and BOT_STATE.notifier is not None
    BOT_STATE.add_event("error", "킬 스위치: 잔고 조회 실패로 매도하지 못했습니다 - 수동 매도 필요 (계좌 확인)")
    BOT_STATE.add_event("kill_switch", "킬 스위치 발동: 손실률 -3.10%")
    BOT_STATE.add_event("order", "초단타 매수 KODEX 200 1주")
    BOT_STATE.add_event("system", "세션 시작 (실전)")
    BOT_STATE.add_event("system", "KIS 연결 끊김 (DNS 실패 - PC 네트워크·절전 확인)", notify=True)
    assert _wait(lambda: len(post.sent) == 3)
    time.sleep(0.05)
    texts = [p["content"] for p in post.sent]
    assert len(texts) == 3 and texts[0].startswith("🚨 [실전투자] ") and texts[0].endswith("수동 매도 필요 (계좌 확인)")
    assert texts[1].startswith("🛑 [실전투자] ") and "손실률 -3.10%" in texts[1]
    assert texts[2].startswith("📢 [실전투자] ") and "KIS 연결 끊김" in texts[2]
    assert post.sent[0]["allowed_mentions"] == {"parse": []}  # @everyone 등 멘션 금지
    assert all("notify" not in e for e in BOT_STATE.snapshot()["events"])  # 플래그는 이벤트에 남지 않는다
    nt.uninstall(1.0)
    assert BOT_STATE.notifier is None


def test_same_message_once_per_window():
    post, now = Post(), [0.0]
    n = _notifier(post, clock=lambda: now[0])
    assert n.send("남은 포지션") is True and n.send("남은 포지션") is False
    now[0] += nt.DEDUPE_SEC + 1
    assert n.send("남은 포지션") is True
    assert _wait(lambda: len(post.sent) == 2)
    n.close(1.0)


def test_old_dedupe_keys_are_pruned():
    post, now = Post(), [10_000.0]
    n = _notifier(post, clock=lambda: now[0])
    n._sent_at = {f"k{i}": 0.0 for i in range(501)}  # 중복 기간이 지난 기록
    assert n.send("새 알림") and list(n._sent_at) == ["새 알림"]
    n.close(1.0)


def test_messages_are_spaced_for_webhook_limit():
    post, times = Post(), []
    orig = post.__call__

    def timed(url, json=None, timeout=None):
        times.append(time.monotonic())
        return orig(url, json=json, timeout=timeout)

    n = _notifier(timed, send_gap_sec=0.2)
    n.send("가")
    n.send("나")
    assert _wait(lambda: len(times) == 2) and times[1] - times[0] >= 0.15  # 디스코드 한도(2초에 5건) 안으로
    n.close(1.0)


def test_close_gives_up_when_queue_stays_full():
    post = Post()
    post.gate = threading.Event()
    n = _notifier(post, queue_max=1)
    n.send("가")
    assert _wait(lambda: n._q.empty())  # 하나는 보내는 중 (막힘)
    n.send("나")  # 큐 가득
    t0 = time.monotonic()
    n.close(0.1)
    assert time.monotonic() - t0 < 0.5  # 다 못 보내도 기다림은 timeout 까지만
    post.gate.set()


def test_send_never_blocks_the_bot():
    post = Post()
    post.gate = threading.Event()
    n = _notifier(post)
    t0 = time.monotonic()
    assert n.send("가") and n.send("나")
    assert time.monotonic() - t0 < 0.2  # 네트워크가 멈춰 있어도 바로 돌아온다
    post.gate.set()
    assert _wait(lambda: len(post.sent) == 2)
    n.close(1.0)


# =============================================================================
# 실패 처리
# =============================================================================

def test_rate_limit_waits_for_retry_after():
    post = Post((429, 0.2), 204)
    n = _notifier(post)
    t0 = time.monotonic()
    n.send("가")
    # 서버가 준 0.2초를 기다린다 (Windows 시계는 15.6ms 단위라 여유를 둔다 - 기본 재시도 간격은 0.01초)
    assert _wait(lambda: len(post.sent) == 1) and post.calls == 2 and time.monotonic() - t0 >= 0.15
    n.close(1.0)


def test_network_errors_retry_then_deliver_without_leaking_url(caplog):
    post = Post(requests.ConnectionError(f"Max retries exceeded with url: {URL}"), 503, 204)
    n = _notifier(post)
    with caplog.at_level("WARNING"):
        n.send("KIS 연결 끊김")
        assert _wait(lambda: len(post.sent) == 1)
    assert post.calls == 3 and "SECRET-TOKEN" not in caplog.text
    n.close(1.0)


def test_rejected_webhook_drops_message_and_warns_once(caplog):
    post = Post(404, 404, 204)
    n = _notifier(post)
    with caplog.at_level("WARNING"):
        n.send("가")
        n.send("나")
        n.send("다")
        assert _wait(lambda: len(post.sent) == 1)
    assert [p["content"] for p in post.sent] == ["다"] and post.calls == 3
    assert caplog.text.count("DISCORD_WEBHOOK_URL") == 1 and "SECRET-TOKEN" not in caplog.text
    n.close(1.0)


def test_gives_up_after_retry_window_and_moves_on(caplog):
    post = Post(*[requests.ConnectionError("down")] * 50)
    n = _notifier(post, retry_for_sec=0.1)
    with caplog.at_level("WARNING"):
        n.send("가")
        assert _wait(lambda: "보내지 못해 버렸습니다" in caplog.text)
    post.answers.clear()  # 네트워크 복구
    n.send("나")
    assert _wait(lambda: [p["content"] for p in post.sent] == ["나"])
    n.close(1.0)


def test_unexpected_post_error_does_not_kill_worker(caplog):
    post = Post(ValueError("weird"), 204)
    n = _notifier(post)
    with caplog.at_level("WARNING"):
        n.send("가")
        n.send("나")
        assert _wait(lambda: [p["content"] for p in post.sent] == ["나"])
    assert "디스코드 알림" in caplog.text
    n.close(1.0)


def test_retry_after_from_header_or_default():
    assert nt._retry_after(FakeHttp(429, {"retry_after": 1.5})) == 1.5
    assert nt._retry_after(FakeHttp(429, None, {"Retry-After": "2"})) == 2.0
    assert nt._retry_after(FakeHttp(429, None, {"Retry-After": "x"})) == 1.0
    assert nt._retry_after(FakeHttp(429, {"retry_after": 999})) == 60.0  # 상한


def test_overflow_drops_and_reports_count():
    post = Post()
    post.gate = threading.Event()
    n = _notifier(post, queue_max=2)
    sent = [n.send(f"알림 {i}") for i in range(6)]
    assert sent.count(False) >= 3  # 하나는 보내는 중, 큐에 2개 - 나머지는 버림
    post.gate.set()
    assert _wait(lambda: post.sent and "생략" in post.sent[-1]["content"])
    n.close(1.0)


def test_close_flushes_pending_and_rejects_new():
    post = Post()
    post.gate = threading.Event()
    n = _notifier(post)
    n.send("가")
    threading.Timer(0.05, post.gate.set).start()
    n.close(2.0)
    assert [p["content"] for p in post.sent] == ["가"] and n.send("나") is False


def test_close_does_not_wait_out_retries():
    post = Post(default=503)
    n = _notifier(post, first_retry_sec=5, max_retry_sec=5)
    n.send("가")
    assert _wait(lambda: post.calls >= 1)
    t0 = time.monotonic()
    n.close(1.0)
    assert time.monotonic() - t0 < 0.8  # 재시도 대기 중이어도 종료가 늦어지지 않는다


def test_notifier_failure_never_breaks_bot_events(caplog):
    def broken(event, flagged):
        raise RuntimeError("notifier bug")

    BOT_STATE.set_notifier(broken)
    with caplog.at_level("ERROR"):
        BOT_STATE.add_event("error", "주문 결과 확인 안 됨")
    assert BOT_STATE.snapshot()["events"][0]["message"] == "주문 결과 확인 안 됨" and "알림" in caplog.text


# =============================================================================
# 봇이 고른 이벤트
# =============================================================================

@pytest.fixture
def flagged(monkeypatch):
    """BOT_STATE 알림 콜백 기록: (kind, message, notify 플래그)."""
    rec = []
    monkeypatch.setattr(BOT_STATE, "_notifier", lambda ev, flag: rec.append((ev["kind"], ev["message"], flag)))
    return rec


def test_network_and_pause_events_are_flagged(flagged):
    from strategy_builder.runtime import session_watch as sw
    sw.watch_network(False, {"down": True, "since": "2026-10-15T13:40:05", "cause": "dns"})
    sw.watch_network(True, {"down": False})
    sw.watch_pause(1000.0, 2000.0)
    sw.watch_power(False, {"on_battery": True, "percent": 30})
    sw.watch_power(True, {"on_battery": False, "percent": 31})  # 충전기 연결은 알리지 않는다 (조치할 것 없음)
    picked = [m for _, m, flag in flagged if flag]
    assert [m.split(" ")[0:3] for m in picked] == [["KIS", "연결", "끊김"], ["KIS", "연결", "복구"], ["프로그램이", "16분", "멈춰"],
                                                   ["전원:", "배터리로", "동작"]]


def test_each_announced_outage_gets_its_recovery_alert(monkeypatch):
    """알린 끊김마다 복구 알림도 한 번씩 간다 - 복구 문구가 늘 같으면 10분 안의 두 번째 '복구'가 중복으로 빠져
    폰에서는 두 번째 끊김이 계속되는 것처럼 보였다 (2026-10-28 커밋 전 검토에서 재현)."""
    from strategy_builder.runtime import session_watch as sw
    post, now, wall = Post(), [0.0], [0.0]
    n = _notifier(post, clock=lambda: now[0])
    BOT_STATE.set_notifier(n.on_event)
    monkeypatch.setattr(sw, "wall_now", lambda: wall[0])
    for start in ("11:00:00", "11:05:00"):  # 5분 간격 - 알림 중복 기간(10분) 안
        wall[0] = datetime.fromisoformat(f"2026-10-28T{start}").timestamp() + 20
        assert sw.watch_network(False, {"down": True, "since": f"2026-10-28T{start}", "cause": "dns"}) is True
        assert sw.watch_network(True, {"down": False}) is False
        now[0] += 300
    assert _wait(lambda: len(post.sent) == 4)
    texts = [p["content"] for p in post.sent]
    assert [("끊김" in t, "복구" in t) for t in texts] == [(True, False), (False, True)] * 2
    n.close(1.0)


def test_close_summary_is_flagged(session, flagged):  # noqa: F811
    session({"069500": LONG})
    assert asyncio.run(_run_session()) == "market_closed"
    assert any(flag and m.startswith("장 마감 체결 대조") for _, m, flag in flagged)
    assert not any(flag and m.startswith("세션 종료") for _, m, flag in flagged)


def test_real_cap_change_is_flagged(flagged, tmp_path, monkeypatch):
    from strategy_builder.runtime import settings as settings_mod
    monkeypatch.setattr(settings_mod, "DEFAULT_PATH", tmp_path / "bot_settings.real.json")
    monkeypatch.setenv("KIS_ENV", "real")
    monkeypatch.setattr(main, "ENV_DV", "real")
    monkeypatch.setattr(main, "MAX_ORDER_AMOUNT", 100_000)
    from dashboard.app import app
    with dashboard_client(app) as c:
        body = c.get("/api/settings").json()["settings"]
        r = c.put("/api/settings", json={**body, "max_order_amount": 200_000, "confirm": "상한 변경"})
        assert r.status_code == 200
    assert any(flag and "1회 주문 상한 변경" in m for _, m, flag in flagged)


# =============================================================================
# 설치 지점
# =============================================================================

def test_dashboard_lifespan_installs_and_removes_notifier(monkeypatch, tmp_path):
    from strategy_builder.runtime import settings as settings_mod
    monkeypatch.setattr(settings_mod, "DEFAULT_PATH", tmp_path / "bot_settings.json")
    monkeypatch.setattr(main, "ENV_DV", "demo")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", URL)
    monkeypatch.setattr(nt.requests, "post", Post())
    from dashboard.app import app
    with dashboard_client(app):
        assert BOT_STATE.notifier is not None
    assert BOT_STATE.notifier is None


def test_cli_installs_and_removes_notifier(monkeypatch):
    seen = []
    monkeypatch.setattr(main, "setup_file_logging", lambda: None)
    monkeypatch.setattr(main, "apply_saved_settings", lambda: None)
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", URL)
    monkeypatch.setattr(nt.requests, "post", Post())

    async def fake_run_bot(stop, *, daily=False):
        seen.append(BOT_STATE.notifier is not None)
        return "stopped"

    monkeypatch.setattr(main, "run_bot", fake_run_bot)
    asyncio.run(main.main())
    assert seen == [True] and BOT_STATE.notifier is None
