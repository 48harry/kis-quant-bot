import json
import logging
import threading
from datetime import date, timedelta
from pathlib import Path

import pytest

import main
from strategy_builder.runtime import BOT_STATE
from strategy_builder.runtime import log_analysis as la
from strategy_builder.runtime.logfiles import (
    DailyJsonlWriter,
    resolve_log_dir,
    setup_file_logging,
    teardown_file_logging,
)
from tests.conftest import dashboard_client

TODAY = date.today().isoformat()


def read_jsonl(path: Path) -> list:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


@pytest.fixture
def log_dir(tmp_path):
    d = setup_file_logging(tmp_path / "logs", keep_days=30)
    yield d
    teardown_file_logging()


# ---------------------------------------------------------------------------
# 파일 기록
# ---------------------------------------------------------------------------

def test_log_dir_resolution(monkeypatch, tmp_path):
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "x"))
    assert resolve_log_dir() == tmp_path / "x"
    monkeypatch.setenv("LOG_DIR", "rel")
    assert resolve_log_dir().name == "rel" and resolve_log_dir().is_absolute()


def test_writes_json_lines_and_errors_with_traceback(log_dir):
    log = logging.getLogger("strategy_builder.core.data_fetcher")
    log.info("잔고 조회 %s", "성공")
    log.warning("호가 조회 실패: 069500")
    try:
        {}["missing"]
    except KeyError:
        log.exception("시그널 판단 에러 (069500)")
    logging.getLogger("uvicorn.access").info("GET /api/status 200")  # 제외 대상

    bot = read_jsonl(log_dir / f"bot-{TODAY}.jsonl")
    errors = read_jsonl(log_dir / f"errors-{TODAY}.jsonl")
    msgs = [r["msg"] for r in bot]
    assert "잔고 조회 성공" in msgs and not any("GET /api/status" in m for m in msgs)
    assert [r["level"] for r in errors] == ["WARNING", "ERROR"]
    exc = errors[1]
    assert exc["exc_type"] == "KeyError" and "Traceback" in exc["exc"]
    assert exc["module"] == "test_logging" and exc["func"] == "test_writes_json_lines_and_errors_with_traceback"


def test_context_extra_is_recorded(log_dir):
    logging.getLogger("main").warning("주문 실패", extra={"ctx": {"code": "069500", "qty": 1}})
    rec = read_jsonl(log_dir / f"errors-{TODAY}.jsonl")[-1]
    assert rec["ctx"] == {"code": "069500", "qty": 1}


def test_daily_rollover_and_retention(tmp_path):
    today = [date(2026, 9, 1)]
    w = DailyJsonlWriter(tmp_path, "bot", keep_days=2, today=lambda: today[0])
    old = tmp_path / "bot-2026-08-01.jsonl"
    old.write_text("{}\n", encoding="utf-8")
    other = tmp_path / "errors-2026-08-01.jsonl"  # 다른 prefix 는 건드리지 않음
    other.write_text("{}\n", encoding="utf-8")
    w.write_line('{"a": 1}')
    today[0] = date(2026, 9, 2)
    w.write_line('{"a": 2}')
    w.close()
    assert (tmp_path / "bot-2026-09-01.jsonl").read_text(encoding="utf-8").strip() == '{"a": 1}'
    assert (tmp_path / "bot-2026-09-02.jsonl").read_text(encoding="utf-8").strip() == '{"a": 2}'
    assert not old.exists() and other.exists()


def test_events_persisted(log_dir):
    BOT_STATE.add_event("order", "매수 접수 KODEX 200 1주", code="069500", ok=True)
    rec = read_jsonl(log_dir / f"events-{TODAY}.jsonl")[-1]
    assert rec["kind"] == "order" and rec["ok"] is True and rec["code"] == "069500"


def test_setup_is_idempotent(tmp_path):
    root = logging.getLogger()
    before = len(root.handlers)
    setup_file_logging(tmp_path / "a")
    setup_file_logging(tmp_path / "b")
    assert len(root.handlers) == before + 2
    teardown_file_logging()
    assert len(root.handlers) == before and BOT_STATE.event_sink is None


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_unhandled_thread_exception_is_logged(log_dir):
    def boom():
        raise RuntimeError("워커 스레드 폭발")

    t = threading.Thread(target=boom, name="worker-x")
    t.start()
    t.join()
    rec = read_jsonl(log_dir / f"errors-{TODAY}.jsonl")[-1]
    assert rec["level"] == "CRITICAL" and rec["exc_type"] == "RuntimeError" and "worker-x" in rec["msg"]


# ---------------------------------------------------------------------------
# 분석
# ---------------------------------------------------------------------------

def test_fingerprint_groups_variable_values():
    a = la.fingerprint("x", "호가 조회 실패: 069500 (12.5초)")
    b = la.fingerprint("x", "호가 조회 실패: 005930 (3초)")
    assert a == b
    c = la.fingerprint("root", "KIS 초당 호출 초과(EGW00201) /uapi/domestic-stock/v1/trading/inquire-balance - 1.0s 후 재시도 1/3")
    assert "/uapi/domestic-stock/v1/trading/inquire-balance" in c
    assert la.fingerprint("x", "주문 실패 'A사'") == la.fingerprint("x", "주문 실패 'B사'")


def _seed(log_dir: Path, day: str = TODAY) -> None:
    errs = [
        {"ts": f"{day}T10:00:00", "level": "WARNING", "logger": "root", "module": "kis_auth", "func": "_url_fetch", "line": 1,
         "msg": "KIS 초당 호출 초과(EGW00201) /uapi/domestic-stock/v1/trading/inquire-balance - 1.0s 후 재시도 1/3"},
        {"ts": f"{day}T10:01:00", "level": "WARNING", "logger": "root", "module": "kis_auth", "func": "_url_fetch", "line": 1,
         "msg": "KIS 초당 호출 초과(EGW00201) /uapi/domestic-stock/v1/trading/inquire-balance - 2.0s 후 재시도 2/3"},
        {"ts": f"{day}T10:02:00", "level": "ERROR", "logger": "root", "module": "kis_auth", "func": "_url_fetch", "line": 2,
         "msg": "KIS 요청 실패 /uapi/domestic-stock/v1/quotations/inquire-price | ReadTimeout: timed out"},
        {"ts": f"{day}T10:03:00", "level": "ERROR", "logger": "root", "module": "kis_auth", "func": "_url_fetch", "line": 3,
         "msg": "KIS HTTP 401 /uapi/domestic-stock/v1/trading/order-cash | expired"},
        {"ts": f"{day}T10:04:00", "level": "ERROR", "logger": "main", "module": "main", "func": "send_json", "line": 9,
         "msg": "틱 처리 예외 (069500) - 다음 틱에서 계속", "exc_type": "ZeroDivisionError",
         "exc": "Traceback (most recent call last):\n  ...\nZeroDivisionError: division by zero"},
    ]
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / f"errors-{day}.jsonl").write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in errs) + "\n{broken",
                                                 encoding="utf-8")
    (log_dir / f"bot-{day}.jsonl").write_text(
        "\n".join(json.dumps({"level": lv}) for lv in ["INFO"] * 5 + ["WARNING"] * 2 + ["ERROR"] * 3), encoding="utf-8")
    events = [
        {"kind": "system", "message": "세션 시작 (모의)"},
        {"kind": "order", "message": "매수 접수 A 1주", "ok": True},
        {"kind": "order", "message": "매수 실패 B 1주", "ok": False, "ts": f"{day}T10:05:00"},
        {"kind": "review", "message": "A [local] 승인 0.60", "approved": True},
        {"kind": "review", "message": "B [local] 거절 0.30", "approved": False},
        {"kind": "kill_switch", "message": "킬 스위치 발동"},
    ]
    (log_dir / f"events-{day}.jsonl").write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events),
                                                 encoding="utf-8")


def test_analyze_aggregates_errors_api_and_events(tmp_path):
    d = tmp_path / "logs"
    _seed(d)
    r = la.analyze(d, days=1)
    assert r["levels"] == {"INFO": 5, "WARNING": 2, "ERROR": 3}
    rate = next(g for g in r["errors"] if "EGW00201" in g["fingerprint"])
    assert rate["count"] == 2  # 재시도 차수·대기시간이 달라도 한 유형
    assert r["errors"][0]["level"] == "ERROR"  # 심각도 우선 정렬
    bal = r["api"]["/uapi/domestic-stock/v1/trading/inquire-balance"]
    assert bal == {"rate_limited": 2}
    assert r["api"]["/uapi/domestic-stock/v1/quotations/inquire-price"] == {"request_failed:ReadTimeout": 1}
    assert r["api"]["/uapi/domestic-stock/v1/trading/order-cash"] == {"http_401": 1}
    assert r["events"] == {"sessions": 1, "orders_ok": 1, "orders_failed": 1, "kill_switch": 1}
    assert r["reviews"] == {"local": {"approved": 1, "rejected": 1}}
    s = " ".join(r["suggestions"])
    assert "ZeroDivisionError" in s and "main.send_json:9" in s and "킬 스위치" in s and "401" in s


@pytest.mark.xfail(strict=True, reason="BUG: '세션 시작 잔고 확인 실패' 이벤트(main._sync_holdings_at_start)도 "
                                        "'세션 시작' 을 포함해 log_analysis._feed_event 가 세션으로 센다")
def test_session_count_ignores_holdings_sync_failure_event(tmp_path):
    d = tmp_path / "logs"
    d.mkdir()
    events = [{"kind": "system", "message": "세션 시작 (실전)"},
              {"kind": "system", "message": "세션 시작 잔고 확인 실패 - 종목별로 확인될 때까지 신규 매수 보류"}]
    (d / f"events-{TODAY}.jsonl").write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events),
                                             encoding="utf-8")
    assert la.analyze(d, days=1)["events"]["sessions"] == 1


def test_analyze_multi_day_and_empty(tmp_path):
    d = tmp_path / "logs"
    yday = (date.today() - timedelta(days=1)).isoformat()
    _seed(d, yday)
    assert la.analyze(d, days=1)["error_groups_total"] == 0
    assert la.analyze(d, days=1)["suggestions"] == ["🟢 특이사항 없음"]
    assert la.analyze(d, days=2)["error_groups_total"] > 0


def test_report_markdown(tmp_path):
    d = tmp_path / "logs"
    _seed(d)
    path = la.write_report(d, days=1)
    md = path.read_text(encoding="utf-8")
    assert path.name == f"report-{TODAY}.md"
    for section in ("## 다음 조치 제안", "## 오류 유형", "## KIS API 실패", "ZeroDivisionError", "inquire-balance"):
        assert section in md


def test_report_keeps_body_when_day_section_fails(tmp_path, monkeypatch, caplog):
    # 2026-11-20 코드 리뷰: 자산배분·오버나잇 절을 만들다 예외가 나면 보고서 파일 자체가 안 써졌다(세션 종료 보고서가 통째로 빠짐)
    from strategy_builder.runtime import alloc_report

    d = tmp_path / "logs"
    _seed(d)
    (d / f"alloc-{TODAY}.jsonl").write_text(json.dumps({"kind": "plan"}) + "\n", encoding="utf-8")
    (d / f"overnight-{TODAY}.jsonl").write_text(json.dumps({"kind": "result", "side": "SELL", "status": "none"}) + "\n",
                                                encoding="utf-8")

    def broken(log_dir, day):
        raise RuntimeError("깨진 기록")

    monkeypatch.setattr(alloc_report, "alloc_section", broken)
    with caplog.at_level(logging.ERROR, logger=la.__name__):
        md = la.write_report(d, days=1).read_text(encoding="utf-8")
    assert "## 오류 유형" in md and "ZeroDivisionError" in md  # 본문은 그대로
    assert "## 자산배분\n\n- 절을 만들지 못했습니다 (RuntimeError: 깨진 기록)" in md
    assert "## 오버나잇\n\n- 아침 매도: 팔 것 없음" in md  # 다른 절은 그대로
    errs = [r for r in caplog.records if r.name == la.__name__]
    assert len(errs) == 1 and errs[0].exc_info is not None  # 스택 포함 오류 로그 - 다음 분석의 오류 유형으로 잡힌다


# ---------------------------------------------------------------------------
# 연동: 대시보드 API / 세션 종료 보고서
# ---------------------------------------------------------------------------

def test_dashboard_log_summary_and_report(tmp_path, monkeypatch):
    d = tmp_path / "dash-logs"
    monkeypatch.setenv("LOG_DIR", str(d))
    monkeypatch.setattr(main, "ENV_DV", "demo")
    monkeypatch.delenv("DASHBOARD_TOKEN", raising=False)
    from strategy_builder.runtime import settings as settings_mod
    monkeypatch.setattr(settings_mod, "DEFAULT_PATH", tmp_path / "bot_settings.json")
    from dashboard.app import app

    with dashboard_client(app) as c:
        _seed(d)
        s = c.get("/api/log-summary").json()
        assert s["levels"]["ERROR"] >= 3 and s["events"]["kill_switch"] == 1 and s["suggestions"]
        r = c.post("/api/log-report").json()
        assert Path(r["path"]).expanduser().exists() and "# 봇 로그 분석 보고서" in r["markdown"]


def test_daily_report_written_on_errors(tmp_path, monkeypatch, caplog):
    d = tmp_path / "logs"
    monkeypatch.setenv("LOG_DIR", str(d))
    _seed(d)
    with caplog.at_level(logging.INFO, logger="main"):
        main.write_daily_report()
    assert (d / "reports" / f"report-{TODAY}.md").exists()
    assert "(오류 3, 경고" in caplog.text


def test_fingerprint_keeps_http_status_and_error_codes():
    a = la.fingerprint("root", "KIS HTTP 401 /uapi/x | expired")
    b = la.fingerprint("root", "KIS HTTP 500 /uapi/x | server error")
    assert "HTTP 401" in a and "HTTP 500" in b and a != b
    assert "APBK0013" in la.fingerprint("x", "주문 실패: [APBK0013] 주문가능금액 초과 123원")


def test_truncated_last_line_does_not_corrupt_next_write(tmp_path):
    f = tmp_path / f"bot-{TODAY}.jsonl"
    f.write_text('{"level": "INFO"}\n{"level": "ERR', encoding="utf-8")  # 강제 종료로 잘린 줄
    w = DailyJsonlWriter(tmp_path, "bot", keep_days=30)
    w.write_line('{"level": "WARNING"}')
    w.close()
    assert la.analyze(tmp_path, days=1)["levels"] == {"INFO": 1, "WARNING": 1}
