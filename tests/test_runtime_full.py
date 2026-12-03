"""
런타임(설정·프리셋·프로필·상태·로그 파일·로그 분석)과 검토기(규칙·문맥·기록), envutil 의 남은 분기.

기존 test_dashboard/test_profiles/test_presets/test_logging/test_review/test_hardening 과 겹치지 않게
경계값·오류 경로·형식 위주로 확인한다. 모든 파일 입출력은 tmp_path 안에서만 한다.
"""

from __future__ import annotations

import json
import logging
import math
import sys
import threading
import types
from dataclasses import replace
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from strategy_builder import envutil
from strategy_builder.review import (
    LocalReviewer,
    PassThroughReviewer,
    ReviewDecision,
    TradeContext,
    build_trade_context,
    create_reviewer,
)
from strategy_builder.review import context as context_mod
from strategy_builder.review import log as review_log
from strategy_builder.review.context import MarketExtrasCache, _pct, _round
from strategy_builder.review.log import DecisionLogger
from strategy_builder.runtime import BOT_STATE, BotSettings, BotState, LogBuffer, SettingsError
from strategy_builder.runtime import log_analysis as la
from strategy_builder.runtime import logfiles, presets, profile, universe
from strategy_builder.runtime import settings as settings_mod
from strategy_builder.runtime import state as state_mod
from strategy_builder.runtime.logfiles import (
    DailyJsonlHandler,
    DailyJsonlWriter,
    EventFileSink,
    asyncio_exception_handler,
    record_to_dict,
    setup_file_logging,
    teardown_file_logging,
)
from tests.test_review import daily

TODAY = date.today().isoformat()


# =============================================================================
# 설정
# =============================================================================

RANGES = [
    # (필드, 하한 OK, 상한 OK, 하한 밖, 상한 밖)
    ("rsi_buy_threshold", 0.01, 100, 0, 100.01),
    ("min_order_interval_sec", 5, 3600, 4, 3601),
    ("max_buys_per_stock_per_day", 0, 50, -1, 51),
    ("max_position_pct", 0.01, 100, 0, 100.01),
    ("kill_switch_loss_pct", 0.5, 50, 0.49, 50.01),
    ("review_cooldown_sec", 0, 86400, -1, 86401),
    ("scalp_order_amount", 10_000, 1_000_000_000, 9_999, 1_000_000_001),
    ("scalp_take_profit_pct", 0.02, 10, 0.019, 10.01),
    ("scalp_stop_loss_pct", 0.02, 10, 0.019, 10.01),
    ("scalp_trailing_pct", 0, 10, -0.01, 10.01),
    ("scalp_max_hold_sec", 10, 23400, 9, 23401),
    ("scalp_max_trades_per_day", 0, 500, -1, 501),
    ("scalp_breakout_sec", 5, 3600, 4, 3601),
    ("scalp_trend_sec", 60, 7200, 59, 7201),
    ("scalp_min_imbalance", 0, 10, -0.01, 10.01),
    ("scalp_cooldown_sec", 0, 3600, -1, 3601),
    ("max_order_amount", 0, 10_000_000_000, -1, 10_000_000_001),
    ("scalp_max_spread_pct", 0.01, 5, 0.009, 5.01),
    ("scalp_min_tp_ticks", 0, 20, -1, 21),
    ("scalp_min_sl_ticks", 0, 20, -1, 21),
    ("scalp_max_adds", 0, 5, -1, 6),
    ("scalp_commission_pct", 0, 1, -0.01, 1.01),
    ("scalp_sell_tax_pct", 0, 1, -0.01, 1.01),
    ("scalp_add_trigger_pct", 0.02, 5, 0.019, 5.01),
    ("scalp_add_ratio", 0.1, 1, 0.09, 1.01),
]


@pytest.mark.parametrize("name,lo,hi,below,above", RANGES, ids=[r[0] for r in RANGES])
def test_validate_range_bounds(name, lo, hi, below, above):
    assert getattr(BotSettings.from_dict({name: lo}), name) == lo
    assert getattr(BotSettings.from_dict({name: hi}), name) == hi
    for bad in (below, above):
        with pytest.raises(SettingsError):
            BotSettings.from_dict({name: bad})


def test_trend_sec_zero_means_off():
    assert BotSettings.from_dict({"scalp_trend_sec": 0}).scalp_trend_sec == 0


@pytest.mark.parametrize("patch,msg", [
    ({"strategy": "hft"}, "전략"),
    ({"trade_reviewer": "gpt"}, "검토기"),
    ({"scalp_mode": "grid"}, "진입 방식"),
    ({"watchlist": {}}, "비어"),
    ({"watchlist": {f"{i:06d}": "x" for i in range(11)}}, "10개 이하"),
    ({"watchlist": {"69500": "K"}}, "형식"),
    ({"watchlist": {"069500": "  "}}, "종목명이 비어"),
    ({"scalp_max_position_amount": 500_000}, "보유 금액 상한"),
    ({"bogus": 1}, "알 수 없는 설정"),
    ({"scalp_max_adds": True}, "숫자가 아님"),
    ({"scalp_max_adds": None}, "숫자가 아님"),
    ({"scalp_max_adds": "abc"}, "형식 오류"),
    ({"scalp_max_adds": 1.5}, "정수여야"),
    ({"scalp_take_profit_pct": float("nan")}, "유한한"),
    ({"scalp_take_profit_pct": "inf"}, "유한한"),
    ({"watchlist": "069500"}, "형식 오류"),
    ({"pairs": ["069500"]}, "형식 오류"),
    ({"scalp_trend_hold": "maybe"}, "켜기/끄기"),
])
def test_from_dict_errors(patch, msg):
    with pytest.raises(SettingsError, match=msg):
        BotSettings.from_dict(patch)


@pytest.mark.parametrize("raw,expected", [(True, True), ("on", True), ("YES", True), (" 1 ", True),
                                          (False, False), ("off", False), ("No", False), (0, False)])
def test_flag_values(raw, expected):
    assert BotSettings.from_dict({"scalp_trend_hold": raw}).scalp_trend_hold is expected


def test_from_dict_normalizes_codes_strings_and_numbers():
    s = BotSettings.from_dict({"watchlist": {" 069500 ": " KODEX 200 ", "114800": "인버스"},
                               "pairs": {"069500": " 114800 ", "": "x"}, "strategy": " SCALP ",
                               "scalp_max_adds": "2.0", "scalp_take_profit_pct": "0.4"})
    assert s.watchlist == {"069500": "KODEX 200", "114800": "인버스"}
    assert s.pairs == {"069500": "114800"} and s.strategy == "scalp"
    assert s.scalp_max_adds == 2 and isinstance(s.scalp_max_adds, int) and s.scalp_take_profit_pct == 0.4


def test_validate_for_profile_paths(monkeypatch):
    monkeypatch.delenv("MAX_ORDER_AMOUNT", raising=False)
    with pytest.raises(SettingsError, match="0\\(제한 없음\\)"):
        BotSettings(max_order_amount=0).validate_for_profile("real")
    with pytest.raises(SettingsError, match="1,000,000원 이하"):
        BotSettings(max_order_amount=1_000_001, scalp_order_amount=10_000).validate_for_profile("real")
    ok = BotSettings(max_order_amount=1_000_000, scalp_order_amount=1_000_000)
    assert ok.validate_for_profile("real") is ok
    with pytest.raises(SettingsError, match="1회 매수 금액"):
        BotSettings(max_order_amount=50_000, scalp_order_amount=60_000).validate_for_profile("demo")
    assert BotSettings(max_order_amount=0).validate_for_profile("demo").max_order_amount == 0


def test_defaults_for_real_respects_lower_env_ceiling(monkeypatch):
    monkeypatch.setenv("MAX_ORDER_AMOUNT", "50000")
    s = BotSettings.defaults_for("real")
    assert s.max_order_amount == 50_000 and s.scalp_order_amount == 50_000
    assert s.watchlist == {"229200": "KODEX 코스닥150"} and s.max_position_pct == 100.0
    monkeypatch.setenv("STRATEGY", "swing_rsi")
    monkeypatch.setenv("TRADE_REVIEWER", "")
    d = BotSettings.defaults_for("demo")
    assert d.strategy == "swing_rsi" and d.trade_reviewer == "local" and d.max_order_amount == 0


def test_removed_reviewer_values_read_as_local(monkeypatch, caplog):
    """삭제한 검토기 값(jev/both)이 예전 설정 파일·.env 에 남아 있어도 '깨진 파일'이 아니라 local 로 읽는다."""
    with caplog.at_level(logging.INFO, logger=settings_mod.__name__):
        assert BotSettings.from_dict({"trade_reviewer": " JEV "}).trade_reviewer == "local"
    assert "삭제된 설정 값 trade_reviewer=jev → local" in caplog.text
    monkeypatch.setenv("TRADE_REVIEWER", "both")
    assert BotSettings.defaults_for("demo").trade_reviewer == "local"
    with pytest.raises(SettingsError, match="검토기"):
        BotSettings(trade_reviewer="jev").validate()


def test_load_missing_file_gives_profile_defaults(monkeypatch, tmp_path):
    monkeypatch.setenv("KIS_ENV", "demo")
    monkeypatch.setattr(profile, "PROJECT_ROOT", tmp_path)  # 예전 공용 파일도 없는 곳
    assert BotSettings.load(tmp_path / "none.json") == BotSettings.defaults_for("demo")


def test_load_keeps_explicit_cap_and_legacy_file_lookup(monkeypatch, tmp_path):
    monkeypatch.setenv("KIS_ENV", "demo")
    f = tmp_path / "s.json"
    f.write_text(json.dumps({"max_order_amount": 500_000, "scalp_order_amount": 400_000}), encoding="utf-8")
    assert BotSettings.load(f).max_order_amount == 500_000
    # 프로필 기본 경로에 파일이 없고 예전 공용 파일만 있으면 그것을 읽는다 (모의만)
    monkeypatch.setattr(settings_mod, "DEFAULT_PATH", None)
    monkeypatch.setattr(profile, "PROJECT_ROOT", tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "bot_settings.json").write_text(json.dumps({"rsi_buy_threshold": 22}), encoding="utf-8")
    assert BotSettings.load().rsi_buy_threshold == 22


def test_save_is_atomic_and_uses_default_path(monkeypatch, tmp_path):
    target = tmp_path / "deep" / "bot.json"
    monkeypatch.setattr(settings_mod, "DEFAULT_PATH", target)
    s = BotSettings(rsi_buy_threshold=27)
    s.save()
    assert target.exists() and not target.with_suffix(".tmp").exists()
    assert json.loads(target.read_text(encoding="utf-8"))["rsi_buy_threshold"] == 27
    assert BotSettings.load() == s
    assert s.to_dict() == json.loads(target.read_text(encoding="utf-8"))


def test_save_failure_leaves_old_file(monkeypatch, tmp_path):
    target = tmp_path / "bot.json"
    BotSettings(rsi_buy_threshold=21).save(target)

    def fail(src, dst):
        raise OSError("locked")

    monkeypatch.setattr(settings_mod.os, "replace", fail)
    with pytest.raises(OSError):
        BotSettings(rsi_buy_threshold=40).save(target)
    assert json.loads(target.read_text(encoding="utf-8"))["rsi_buy_threshold"] == 21


def test_resolve_path_priority(monkeypatch, tmp_path):
    monkeypatch.setenv("KIS_ENV", "real")
    monkeypatch.setattr(settings_mod, "DEFAULT_PATH", None)
    assert settings_mod.resolve_path().name == "bot_settings.real.json"
    monkeypatch.setattr(settings_mod, "DEFAULT_PATH", tmp_path / "d.json")
    assert settings_mod.resolve_path() == tmp_path / "d.json"
    assert settings_mod.resolve_path(tmp_path / "x.json") == tmp_path / "x.json"


@pytest.mark.parametrize("field,value,restart", [
    ("watchlist", {"229200": "KODEX 코스닥150"}, True),
    ("trade_reviewer", "off", True),
    ("strategy", "swing_rsi", True),
    ("pairs", {}, False),
    ("max_order_amount", 5, False),
])
def test_diff_requires_restart(field, value, restart):
    base = BotSettings()
    assert base.diff_requires_restart(replace(base, **{field: value})) is restart


def test_changes_from_lists_changed_fields():
    # 10/21 09:18 실전 설정 변경이 이벤트에 '설정 변경' 만 남아 무엇이 바뀌었는지 분석할 수 없었다
    base = BotSettings.from_dict({"watchlist": {"069500": "KODEX 200", "229200": "KODEX 코스닥150"}})
    new = replace(base, watchlist={"069500": "KODEX200", "091160": "KODEX 반도체"},
                  scalp_stop_loss_pct=0.25, scalp_regime_exit=False, alloc_cash_code="153130")
    assert new.changes_from(base) == [
        "watchlist +091160(KODEX 반도체) -229200(KODEX 코스닥150) 069500(KODEX 200→KODEX200)",
        "scalp_stop_loss_pct 0.15→0.25",
        "scalp_regime_exit True→False",
        "alloc_cash_code ''→'153130'",  # 빈 문자열도 보이게 따옴표
    ]
    assert base.changes_from(replace(base)) == []


def test_apply_sets_every_global(monkeypatch):
    monkeypatch.setenv("TRADE_REVIEWER", "local")  # apply 가 바꾸는 값을 테스트 후 복원
    mod = types.ModuleType("fake_main")
    s = BotSettings.from_dict({"watchlist": {"069500": "A", "114800": "B"}, "kill_switch_loss_pct": 2.5,
                               "trade_reviewer": "off", "max_order_amount": 300_000,
                               "scalp_order_amount": 200_000, "review_cooldown_sec": 7})
    s.apply(mod)
    assert mod.WATCHLIST == {"069500": "A", "114800": "B"} and mod.STRATEGY == "scalp"
    assert mod.KILL_SWITCH_LOSS_RATE == pytest.approx(-0.025) and mod.REVIEW_COOLDOWN_SEC == 7
    assert mod.MAX_ORDER_AMOUNT == 300_000 and mod.SCALP_PARAMS.order_amount == 200_000
    assert mod.PAIRS == {"069500": "114800", "114800": "069500"}
    assert (mod.RSI_BUY_THRESHOLD, mod.MIN_ORDER_INTERVAL_SEC, mod.MAX_BUYS_PER_STOCK_PER_DAY,
            mod.MAX_POSITION_PCT) == (30.0, 60, 3, 20.0)
    import os
    assert os.environ["TRADE_REVIEWER"] == "off"
    mod.WATCHLIST["999999"] = "x"
    assert "999999" not in s.watchlist  # 사본


def test_scalp_params_on_custom_base():
    from strategy_builder.strategies import ScalpParams
    base = ScalpParams(flatten_at="15:15", order_amount=1)  # flatten_at 은 설정에 없는 필드 - base 값 유지
    p = BotSettings(scalp_order_amount=50_000).scalp_params(base)
    assert p.flatten_at == "15:15" and p.order_amount == 50_000 and base.order_amount == 1


# =============================================================================
# 프리셋 · 프로필 · 후보 목록
# =============================================================================

def test_preset_lookup_apply_match_and_scalp_params():
    with pytest.raises(KeyError, match="알 수 없는 프리셋: nope"):
        presets.get_preset("nope")
    custom = replace(BotSettings(), scalp_take_profit_pct=0.33)
    assert presets.match_preset(custom) is None
    assert presets.match_preset(BotSettings()) == "balanced"
    for key in ("defensive", "trend", "reversion"):
        applied = presets.apply_preset(custom, key)
        assert presets.match_preset(applied) == key and applied.watchlist == custom.watchlist
    d = presets.get_preset("trend").to_dict()
    d["values"]["scalp_max_adds"] = 99
    assert presets.get_preset("trend").values["scalp_max_adds"] == 2  # 사본
    from strategy_builder.strategies import ScalpParams
    p = presets.preset_scalp_params("reversion", ScalpParams(order_amount=90_000))
    assert p.mode == "reversion" and p.order_amount == 90_000 and p.trailing_pct == 0.0


@pytest.mark.parametrize("raw,ceiling,default", [
    ("", 1_000_000, 100_000), ("abc", 100_000, 100_000), ("-5", 1_000_000, 100_000),
    ("0", 1_000_000, 100_000), ("50000", 50_000, 50_000), ("5000000", 5_000_000, 100_000),
])
def test_profile_order_ceiling_and_default(monkeypatch, raw, ceiling, default):
    monkeypatch.setenv("MAX_ORDER_AMOUNT", raw)
    assert profile.order_ceiling("real") == ceiling and profile.max_order_amount("real") == default
    assert profile.order_ceiling("demo") == 0 and profile.max_order_amount("demo") == 0
    assert settings_mod.profile_max_order_amount("real") == default


def test_profile_helpers(monkeypatch):
    monkeypatch.setenv("KIS_ENV", " PROD ")
    assert profile.current() == "real" and profile.other() == "demo" and profile.other("demo") == "real"
    assert profile.log_subdir() == "logs/real" and profile.log_subdir("demo") == "logs/demo"
    assert profile.settings_path("demo").name == "bot_settings.demo.json"
    assert profile.legacy_settings_path().name == "bot_settings.json"
    monkeypatch.setenv("DASHBOARD_PORT_REAL", "80")  # 범위 밖 → 기본
    assert profile.port() == 8101
    monkeypatch.setenv("DASHBOARD_PORT_DEMO", "9100")
    assert profile.port("demo") == 9100
    assert profile.normalize(None) == "demo" and profile.LABELS["real"] == "실전투자"


def test_universe_helpers():
    items = universe.catalog()
    assert [i["code"] for i in items] == universe.catalog_codes()
    assert items[0] == universe.ETF_CATALOG[0].to_dict()
    assert all(not universe.EXCLUDED_NAME_PATTERN.search(i["name"]) for i in items)


# =============================================================================
# 상태 · 로그 버퍼
# =============================================================================

def test_state_status_since_changes_only_on_new_status(monkeypatch):
    ticks = iter(f"2026-09-29T10:00:{i:02d}" for i in range(60))
    monkeypatch.setattr(state_mod, "_now_iso", lambda: next(ticks))
    st = BotState()
    st.set_status("starting")
    snap = st.snapshot()
    assert snap["started_at"] is not None and snap["status_label"] == "시작 중"
    st.set_status("running", "a")
    since = st.snapshot()["status_since"]
    st.set_status("running", "b")
    assert st.snapshot()["status_since"] == since and st.snapshot()["status_msg"] == "b"
    with pytest.raises(AssertionError):
        st.set_status("sleeping")


def test_state_limits_snapshot_copy_and_reset_keeps_sink():
    got = []
    st = BotState(equity_points=2, events=3)
    st.set_event_sink(got.append)
    for i in range(5):
        st.add_event("order", f"e{i}", ok=True)
        st.record_equity(1000 + i)
    snap = st.snapshot()
    assert [e["message"] for e in snap["events"]] == ["e4", "e3", "e2"]  # 최신순, 3개
    assert [p[1] for p in snap["equity"]] == [1003.0, 1004.0]
    assert [e["seq"] for e in got] == [1, 2, 3, 4, 5]
    got[0]["message"] = "changed"
    assert st.snapshot()["events"][-1]["message"] == "e2"  # 싱크에는 사본
    st.set_session("demo", "local", {"069500": "K"})
    st.update_stock("069500", position={"qty": 1})
    st.update_kill_switch(baseline=1.0)
    snap = st.snapshot()
    snap["stocks"][0]["position"]["qty"] = 99
    assert st.snapshot()["stocks"][0]["position"]["qty"] == 1  # 깊은 사본
    st.update_stock("114800", price=5)  # 없는 종목은 행을 만든다
    assert {s["code"] for s in st.snapshot()["stocks"]} == {"069500", "114800"}
    st.reset()
    assert st.snapshot()["events"] == [] and st.event_sink is not None and st.status == "stopped"
    st.set_session("real", "off", {})
    assert st.snapshot()["kill_switch"] == {} and st.snapshot()["env_dv"] == "real"


def _record(name: str, msg, args=(), level=logging.INFO) -> logging.LogRecord:
    return logging.LogRecord(name, level, __file__, 1, msg, args, None)


def test_log_buffer_since_limit_exclusion_and_format_errors():
    buf = LogBuffer(capacity=5)
    for i in range(7):
        buf.emit(_record("main", "line %d", (i,)))
    buf.emit(_record("uvicorn.access", "GET /api/status"))
    buf.emit(_record("httpx", "request"))
    buf.emit(_record("main", "bad %d", ("x",)))  # 포맷 오류 → 원문
    assert buf.last_seq == 8
    rows = buf.since(0)
    assert [r["message"] for r in rows] == ["line 3", "line 4", "line 5", "line 6", "bad %d"]
    assert [r["seq"] for r in buf.since(6)] == [7, 8]
    assert [r["message"] for r in buf.since(0, limit=2)] == ["line 6", "bad %d"]
    assert buf.since(8) == [] and rows[0]["level"] == "INFO" and rows[0]["name"] == "main"


# =============================================================================
# 로그 파일
# =============================================================================

def test_record_to_dict_handles_bad_format_ctx_and_exception():
    rec = _record("x", "value %d", ("oops",), logging.ERROR)
    rec.ctx = {"code": "069500"}
    try:
        raise KeyError("k")
    except KeyError:
        rec.exc_info = sys.exc_info()
    d = record_to_dict(rec)
    assert d["msg"] == "value %d" and d["ctx"] == {"code": "069500"}
    assert d["exc_type"] == "KeyError" and "Traceback" in d["exc"] and d["level"] == "ERROR"
    rec2 = _record("x", "plain")
    rec2.ctx = "not a dict"
    assert "ctx" not in record_to_dict(rec2) and "exc" not in record_to_dict(rec2)


def test_writer_reopens_after_close_and_repairs_truncated_line(tmp_path):
    w = DailyJsonlWriter(tmp_path, "ticks", 30, today=lambda: date(2026, 9, 29))
    w.write_line('{"a": 1}')
    w.close()
    w.close()  # 두 번 닫아도 안전
    w.write_line('{"a": 2}')
    w.close()
    path = w.path_for(date(2026, 9, 29))
    with path.open("a", encoding="utf-8") as f:
        f.write('{"trunc')  # 강제 종료로 잘린 줄
    w.write_line('{"a": 3}')
    w.close()
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines == ['{"a": 1}', '{"a": 2}', '{"trunc', '{"a": 3}']


def test_writer_cleanup_skips_foreign_and_invalid_dates(tmp_path):
    for name in ("bot-x.jsonl", "bot-2026-13-45.jsonl", "bot-2026-01-01.jsonl", "bot-2026-09-28.jsonl"):
        (tmp_path / name).write_text("{}\n", encoding="utf-8")
    w = DailyJsonlWriter(tmp_path, "bot", keep_days=5, today=lambda: date(2026, 9, 29))
    w.write_line("{}")
    w.close()
    left = sorted(p.name for p in tmp_path.iterdir())
    assert left == ["bot-2026-09-28.jsonl", "bot-2026-09-29.jsonl", "bot-2026-13-45.jsonl", "bot-x.jsonl"]


def test_handler_skips_excluded_and_survives_write_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(logging, "raiseExceptions", False)
    w = DailyJsonlWriter(tmp_path, "bot", 30)
    h = DailyJsonlHandler(w, logging.INFO)
    h.emit(_record("urllib3.connectionpool", "noise"))
    assert not list(tmp_path.iterdir())

    def boom(line):
        raise OSError("disk full")

    w.write_line = boom
    h.emit(_record("main", "hello"))  # handleError 로 넘기고 예외 없음
    h.close()


def test_event_sink_write_failure_is_logged(caplog):
    class Broken:
        def write_line(self, line):
            raise OSError("readonly")

    with caplog.at_level(logging.ERROR, logger=logfiles.__name__):
        EventFileSink(Broken())({"kind": "order", "obj": object()})
    assert "이벤트 파일 기록 실패" in caplog.text


def test_setup_raises_root_level_and_hooks_log_unhandled(tmp_path):
    root = logging.getLogger()
    old_level = root.level
    root.setLevel(logging.WARNING)
    orig_sys, orig_thread = sys.excepthook, threading.excepthook
    prev = []
    rec_sys, rec_thread = (lambda *a: prev.append("sys")), (lambda a: prev.append("thread"))
    sys.excepthook, threading.excepthook = rec_sys, rec_thread  # 설치 전 훅 = 기록기 (이어서 불리는지 확인)
    try:
        path = setup_file_logging(tmp_path / "logs", keep_days=3)
        assert path == tmp_path / "logs" and root.level == logging.INFO
        assert sys.excepthook is not rec_sys and threading.excepthook is not rec_thread
        try:
            raise ValueError("main boom")
        except ValueError as e:
            sys.excepthook(ValueError, e, e.__traceback__)
        sys.excepthook(KeyboardInterrupt, KeyboardInterrupt(), None)  # Ctrl+C 는 기록 안 함
        args = threading.ExceptHookArgs([SystemExit, SystemExit(0), None, None])
        threading.excepthook(args)  # SystemExit 은 기록 안 함
        asyncio_exception_handler(None, {"message": "task died", "exception": RuntimeError("x")})
        asyncio_exception_handler(None, {"message": "no exception"})
        assert prev == ["sys", "sys", "thread"]
        teardown_file_logging()
        assert sys.excepthook is rec_sys and threading.excepthook is rec_thread  # 복원
        errors = [json.loads(line) for line in
                  (tmp_path / "logs" / f"errors-{TODAY}.jsonl").read_text(encoding="utf-8").splitlines()]
        msgs = [e["msg"] for e in errors]
        assert "처리되지 않은 예외: main boom" in msgs
        assert "asyncio 예외: task died" in msgs and "asyncio 예외: no exception" in msgs
        assert not any("KeyboardInterrupt" in m or "SystemExit" in m for m in msgs)
    finally:
        teardown_file_logging()
        root.setLevel(old_level)
        sys.excepthook, threading.excepthook = orig_sys, orig_thread


def test_hook_install_twice_keeps_original_and_teardown_idempotent():
    orig = sys.excepthook
    try:
        logfiles._install_exception_hooks()
        logfiles._install_exception_hooks()  # 두 번 설치해도 원래 훅을 기억
        assert logfiles._prev_hooks[0] is orig
    finally:
        teardown_file_logging()
        teardown_file_logging()
    assert sys.excepthook is orig and logfiles._prev_hooks is None


def test_resolve_log_dir_and_retention(monkeypatch, tmp_path):
    assert logfiles.resolve_log_dir(tmp_path) == tmp_path
    assert logfiles.resolve_log_dir("rel/logs") == profile.PROJECT_ROOT / "rel" / "logs"
    monkeypatch.delenv("LOG_DIR")
    monkeypatch.setenv("KIS_ENV", "real")
    assert logfiles.resolve_log_dir() == profile.PROJECT_ROOT / "logs" / "real"
    monkeypatch.setenv("LOG_RETENTION_DAYS", "0")
    assert logfiles.retention_days() == 30
    monkeypatch.setenv("LOG_RETENTION_DAYS", "7")
    assert logfiles.retention_days() == 7


# =============================================================================
# 로그 분석
# =============================================================================

@pytest.mark.parametrize("msg,expected", [
    ("", "x: "),
    ("재시도 1.0s 후", "x: 재시도 # 후"),
    ("첫 줄 12\n둘째 줄 99", "x: 첫 줄 #"),
    ("KIS HTTP 500 /uapi/a-b/v1/c 3회", "x: KIS HTTP 500 /uapi/a-b/v1/c #회"),
    ("EGW00201 APBK0013 코드 -1,234", "x: EGW00201 APBK0013 코드 #"),
    ('종목 "삼성전자" 실패', "x: 종목 '…' 실패"),
])
def test_fingerprint_normalisation(msg, expected):
    assert la.fingerprint("x", msg) == expected


# 2026-09-29 수정된 결함의 회귀 테스트
def test_fingerprint_percent_unit_is_absorbed():
    assert la.fingerprint("x", "손실 3% 초과") == "x: 손실 # 초과"


def test_fingerprint_groups_units_at_end_of_message():
    assert la.fingerprint("x", "재시도 1.0s 후 3%") == la.fingerprint("x", "재시도 12s 후 45%")


def test_fingerprint_truncates_first_line():
    assert len(la.fingerprint("x", "가" * 500)) == len("x: ") + 120


def test_iter_and_parse_jsonl(tmp_path):
    f = tmp_path / "a.jsonl"
    f.write_text('{"a": 1}\n\n[1, 2]\n{"b"\n{"c": 3}\n', encoding="utf-8")
    assert list(la.iter_jsonl([tmp_path / "missing.jsonl", f])) == [{"a": 1}, {"c": 3}]
    assert la.parse_jsonl_line("   ") is None and la.parse_jsonl_line('"s"') is None
    assert la.parse_jsonl_line('{"x": 1}') == {"x": 1}


def _write(path: Path, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        for r in rows:
            f.write((r if isinstance(r, str) else json.dumps(r, ensure_ascii=False)) + "\n")


def _err(day: str, level: str, msg: str, **kw):
    return {"ts": f"{day}T10:00:00", "level": level, "logger": "main", "msg": msg, "module": "main",
            "func": "f", "line": 1, **kw}


def test_analyze_merges_days_upgrades_level_and_counts_events(tmp_path):
    la.clear_cache()
    d1, d2 = date(2026, 9, 28), date(2026, 9, 29)
    _write(tmp_path / f"errors-{d1}.jsonl", [_err(str(d1), "WARNING", "호가 실패 1"),
                                            _err(str(d1), "ERROR", "호가 실패 2")])
    _write(tmp_path / f"errors-{d2}.jsonl", [_err(str(d2), "WARNING", "호가 실패 3"),
                                            _err(str(d2), "CRITICAL", "크래시", exc_type="KeyError", exc="Traceback..."),
                                            "not json"])
    _write(tmp_path / f"events-{d2}.jsonl", [
        {"kind": "error", "message": "세션 오류"}, {"kind": "system", "message": "세션 시작 (모의)"},
        {"kind": "system", "message": "세션 종료"}, {"kind": "order", "ok": False, "message": "실패1", "ts": "t"},
        {"kind": "review", "approved": False, "message": "그냥 문구"}, "garbage", {"kind": "unknown"},
    ])
    _write(tmp_path / f"bot-{d2}.jsonl", ['{"level": "INFO"}', '{"level": "ERROR"}', "no level"])
    r = la.analyze(tmp_path, days=2, end=d2)
    g = next(e for e in r["errors"] if e["fingerprint"].startswith("main: 호가 실패"))
    assert g["count"] == 3 and g["level"] == "ERROR" and g["last"].startswith(str(d2))
    assert r["errors"][0]["level"] == "CRITICAL"  # 심각도 순
    assert r["events"] == {"bot_errors": 1, "sessions": 1, "orders_failed": 1}
    assert r["reviews"] == {"?": {"rejected": 1}} and r["order_fail_samples"] == ["t 실패1"]
    assert r["levels"] == {"INFO": 1, "ERROR": 1} and r["period"]["days"] == 2
    assert any("봇 오류 정지 1회" in s for s in r["suggestions"])
    md = la.render_markdown(r)
    assert f"({d1} ~ {d2})" in md and "### KeyError" in md and "## 주문 실패 샘플" in md
    path = la.write_report(tmp_path, days=2, end=d2, result=r)
    assert path.name == f"report-{d1}_{d2}.md" and path.parent == tmp_path / "reports"
    assert la.analyze(tmp_path, days=0, end=d2)["period"]["days"] == 1


def test_analyze_multi_day_upgrades_warning_group_from_later_day(tmp_path):
    la.clear_cache()
    d1, d2 = date(2026, 9, 27), date(2026, 9, 28)
    _write(tmp_path / f"errors-{d1}.jsonl", [_err(str(d1), "WARNING", "잔고 실패 1")])
    _write(tmp_path / f"errors-{d2}.jsonl", [_err(str(d2), "ERROR", "잔고 실패 2")])
    g = la.analyze(tmp_path, days=2, end=d2)["errors"][0]
    assert (g["count"], g["level"]) == (2, "ERROR")
    la.clear_cache()


def test_analyze_cache_eviction_and_read_error(tmp_path, monkeypatch):
    la.clear_cache()
    monkeypatch.setattr(la, "_CACHE_MAX", 1)
    day = date(2026, 9, 29)
    _write(tmp_path / f"bot-{day}.jsonl", ['{"level": "INFO"}'])
    _write(tmp_path / f"errors-{day}.jsonl", [_err(str(day), "ERROR", "x")])
    r = la.analyze(tmp_path, end=day)
    assert r["levels"] == {"INFO": 1} and len(la._cache) == 1
    la.clear_cache()
    real_open = Path.open

    def failing_open(self, *a, **k):
        if self.name.startswith("errors-"):
            raise OSError("locked")
        return real_open(self, *a, **k)

    monkeypatch.setattr(Path, "open", failing_open)
    assert la.analyze(tmp_path, end=day)["errors"] == []  # 읽기 실패 → 빈 집계
    la.clear_cache()


def _result(**kw):
    base = {"period": {"start": "2026-09-29", "end": "2026-09-29", "days": 1}, "log_dir": "x",
            "levels": {}, "error_groups_total": 0, "errors": [], "api": {}, "events": {}, "reviews": {},
            "order_fail_samples": []}
    base.update(kw)
    return base


@pytest.mark.parametrize("kw,needle", [
    ({"errors": [{"exc": "tb", "exc_type": "KeyError", "where": "m.f:1", "count": 2}]}, "처리되지 않은 예외 1종"),
    ({"events": {"kill_switch": 2}}, "킬 스위치 2회"),
    ({"events": {"bot_errors": 1}}, "봇 오류 정지 1회"),
    ({"events": {"orders_failed": 4}}, "주문 실패 4건"),
    ({"api": {"/uapi/a": {"rate_limited": 51}}}, "하루 평균 51회"),
    ({"api": {"/uapi/a": {"request_failed:ReadTimeout": 3}}}, "요청 실패(타임아웃 등) 3회"),
    ({"api": {"/uapi/a": {"http_401": 2}}}, "HTTP 오류 2회"),
    ({"reviews": {"local": {"rejected": 10}}}, "검토기 `local` 가 10건 모두 거절"),
    ({}, "🟢 특이사항 없음"),
])
def test_suggest_rules(kw, needle):
    out = la.suggest(_result(**kw))
    assert any(needle in s for s in out), out


QUOTE = "/uapi/domestic-stock/v1/quotations/inquire-asking-price-exp-ccn"
BALANCE = "/uapi/domestic-stock/v1/trading/inquire-balance"


# 2026-10-20: 실전 보고서가 모의 변수(KIS_MIN_INTERVAL_DEMO)를 권하고, 거부율 1.5% 인데도 건수로 경고했다
@pytest.mark.parametrize("log_dir,var", [("logs/real", "KIS_MIN_INTERVAL_REAL"), ("logs/demo", "KIS_MIN_INTERVAL_DEMO")])
def test_suggest_rate_limit_names_the_account_variable(log_dir, var):
    out = la.suggest(_result(log_dir=log_dir, api={QUOTE: {"rate_limited": 2000}}))
    assert len(out) == 1 and "호가 조회 초당 호출 초과가 하루 평균 2000회" in out[0]
    assert var in out[0] and ("DEMO" in var) == ("DEMO" in out[0])


def test_suggest_quote_rate_limit_uses_feed_reject_rate_when_ticks_exist():
    feed = {"reject_rate": 0.015, "quote_rejects": 2000, "median_interval": 1.0, "poll_interval": 1.0,
            "outages_total": 0, "ticks": 130000}
    assert la.suggest(_result(log_dir="logs/real", api={QUOTE: {"rate_limited": 2000}}, feed=feed)) == ["🟢 특이사항 없음"]
    feed["reject_rate"] = 0.08
    out = la.suggest(_result(log_dir="logs/real", api={QUOTE: {"rate_limited": 2000}}, feed=feed))
    assert len(out) == 1 and "거부율 8.0%" in out[0] and "KIS_MIN_INTERVAL_REAL" in out[0] and "DEMO" not in out[0]
    # 틱 파일이 없으면(틱 0) 건수로 본다
    out = la.suggest(_result(api={QUOTE: {"rate_limited": 2000}}, feed=dict(feed, ticks=0, reject_rate=None)))
    assert "하루 평균 2000회" in out[0] and "KIS_MIN_INTERVAL_REAL`/`KIS_MIN_INTERVAL_DEMO" in out[0]


def test_suggest_ledger_rate_limit_points_to_balance_interval():
    out = la.suggest(_result(log_dir="logs/real", api={BALANCE: {"rate_limited": 187}}))
    assert len(out) == 1 and "잔고·체결 조회(계좌 계열)" in out[0] and "KIS_BALANCE_MIN_INTERVAL_SEC" in out[0]


# 2026-10-22: 첫 거부 141건 모두 직전 3초 안 다른 원장 호출이 없었다 - 간격을 늘리라는 예전 제안은 틀렸다
def test_suggest_ledger_rate_limit_by_previous_ledger_call():
    idle = la.suggest(_result(api={BALANCE: {"rate_limited": 187}}, ledger_trace={"idle": 141, "busy": {}}))
    assert len(idle) == 1 and idle[0].startswith("🟡") and "첫 거부 141건 중 141건" in idle[0]
    assert "KIS 쪽 제한" in idle[0] and "검토하세요" not in idle[0]
    busy = la.suggest(_result(api={BALANCE: {"rate_limited": 187}},
                              ledger_trace={"idle": 5, "busy": {"inquire-daily-ccld": 30, "inquire-balance": 5}}))
    assert len(busy) == 1 and busy[0].startswith("🟠") and "첫 거부 40건 중 35건이" in busy[0]
    assert "최다 `inquire-daily-ccld` 30건" in busy[0] and "KIS_BALANCE_MIN_INTERVAL_SEC" in busy[0]


def test_analyze_counts_previous_ledger_call_of_first_rejections(tmp_path):
    day = date(2026, 10, 22)
    head = f"KIS 초당 호출 초과(EGW00215) {BALANCE} - "
    msgs = [head + "1.0s 후 재시도 1/3 | 직전 원장 호출 inquire-balance 19.16초 전 (3초 안 0건)",
            head + "1.0s 후 재시도 1/3 | 직전 원장 호출 없음",
            head + "1.0s 후 재시도 1/3 | 직전 원장 호출 inquire-daily-ccld 0.40초 전 (3초 안 2건)",
            head + "2.0s 후 재시도 2/3 | 직전 원장 호출 inquire-balance(이 요청 이전 시도) 1.02초 전 (3초 안 1건)",
            head + "1.0s 후 재시도 1/3",  # 진단 문구가 생기기 전 로그
            f"KIS 초당 호출 초과(EGW00201) {QUOTE} - 1.0s 후 재시도 1/1"]
    (tmp_path / f"errors-{day}.jsonl").write_text("".join(
        json.dumps({"ts": "2026-10-22T10:00:00", "level": "WARNING", "logger": "root", "msg": m},
                   ensure_ascii=False) + "\n" for m in msgs), encoding="utf-8")
    r = la.analyze(tmp_path, end=day)
    assert r["ledger_trace"] == {"idle": 2, "busy": {"inquire-daily-ccld": 1}}
    assert r["api"][BALANCE]["rate_limited"] == 5 and r["api"][QUOTE]["rate_limited"] == 1
    md = la.render_markdown(r)
    assert "- 원장 한도(EGW00215) 첫 거부의 직전 3초 안 다른 원장 호출: 없음 2건 · 있음 1건 (`inquire-daily-ccld` 1)" in md
    assert "다른 원장 호출:" not in la.render_markdown(_result(suggestions=[]))  # 진단 문구가 없으면 줄도 없다


# 2026-10-23: 재시도를 다 쓴 초당 호출 초과(HTTP 500 + EGW00201/EGW00215 본문)를 HTTP 오류로 세어 매일
# '401/403 이면 토큰·앱키' 경고가 떴다 - 10/19~23 실전 HTTP 오류 141건이 모두 이 경우 (research-log §2-14)
def test_analyze_counts_exhausted_rate_retries_apart_from_http_errors(tmp_path):
    day = date(2026, 10, 23)
    order = "/uapi/domestic-stock/v1/trading/order-cash"
    msgs = [f'KIS HTTP 500 {QUOTE} | {{"rt_cd":"1","msg1":"초당 거래건수를 초과하였습니다.","msg_cd":"EGW00201"}}',
            f"KIS HTTP 500 {QUOTE} | EGW00201",
            f'KIS HTTP 500 {BALANCE} | {{"rt_cd":"1","msg_cd":"EGW00215","msg1":"초당 거래건수"}}',
            f'KIS HTTP 500 {BALANCE} | {{"rt_cd":"1","msg_cd":"APBK0952","msg1":"주문가능금액을 초과"}}',
            f"KIS HTTP 401 {order} | expired"]
    (tmp_path / f"errors-{day}.jsonl").write_text("".join(
        json.dumps({"ts": "2026-10-23T10:00:00", "level": "ERROR", "logger": "root", "msg": m},
                   ensure_ascii=False) + "\n" for m in msgs), encoding="utf-8")
    r = la.analyze(tmp_path, end=day)
    assert r["api"] == {QUOTE: {"rate_exhausted": 2}, BALANCE: {"rate_exhausted": 1, "http_500": 1},
                        order: {"http_401": 1}}
    assert [s for s in r["suggestions"] if "HTTP 오류" in s] == [
        "🟠 KIS HTTP 오류 2회 - 엔드포인트별 표에서 상태코드를 확인하세요 (401/403 이면 토큰·앱키)."]
    md = la.render_markdown(r)
    assert "| 엔드포인트 | 초당 호출 초과 | 재시도 소진 | 요청 실패 | HTTP 오류 |" in md
    assert f"| `{QUOTE}` | 0 | 2 | 0 | 0 |" in md and f"| `{BALANCE}` | 0 | 1 | 0 | 500×1 |" in md
    # 재시도 소진만 있으면 경고하지 않는다 (호가 조회는 다음 틱이 대신하고, 잔고는 킬 스위치 점검 한 번을 건너뛴다)
    assert la.suggest(_result(api={QUOTE: {"rate_exhausted": 30}, BALANCE: {"rate_exhausted": 6}})) == ["🟢 특이사항 없음"]


def test_suggest_thresholds_not_met():
    r = _result(api={"/uapi/a": {"rate_limited": 100}}, period={"start": "a", "end": "b", "days": 2},
                reviews={"local": {"rejected": 9}, "off": {"approved": 1, "rejected": 20}})
    assert la.suggest(r) == ["🟢 특이사항 없음"]  # 하루 평균 50회 이하, 거절 9건·승인 있음


def test_render_markdown_empty_and_full():
    empty = _result(suggestions=["🟢 특이사항 없음"])
    md = la.render_markdown(empty)
    assert "# 봇 로그 분석 보고서 (2026-09-29)" in md and "오류 없음" in md and "실패 없음" in md
    assert "검토 기록 없음" in md and "주문 실패 샘플" not in md
    full = _result(errors=[{"fingerprint": "main: a|b", "level": "ERROR", "count": 1, "last": "2026-09-29T10:00:00",
                            "where": "m.f:1", "exc": None}],
                   error_groups_total=5, api={"/uapi/x": {"rate_limited": 1, "rate_exhausted": 3, "http_500": 2,
                                                          "request_failed:X": 1}},
                   reviews={"local": {"approved": 1}}, order_fail_samples=["s1"], suggestions=["x"])
    md = la.render_markdown(full)
    assert "main: a\\|b" in md and "(상위 1 / 전체 5)" in md and "| `/uapi/x` | 1 | 3 | 1 | 500×2 |" in md
    assert "- `local`: 승인 1 · 거절 0" in md and "- s1" in md and "```" not in md


# =============================================================================
# 검토기
# =============================================================================

def _ctx(**kw) -> TradeContext:
    base = dict(stock_code="069500", stock_name="K", action="BUY", signal_reason="r", price=100.0, as_of="20260929")
    base.update(kw)
    return TradeContext(**base)


@pytest.mark.parametrize("kw,delta,needle", [
    ({"ret_5d_pct": -10}, -0.20, "5일"),
    ({"ret_1d_pct": -5}, -0.10, "당일"),
    ({"disparity_ma60": 100}, +0.10, "MA60 위"),
    ({"disparity_ma60": 84.9}, -0.15, "장기 이탈"),
    ({"disparity_ma60": 90}, 0.0, "특이사항 없음"),
    ({"drawdown_60d_pct": -30}, -0.10, "60일 고점"),
    ({"atr_pct": 6}, -0.10, "고변동"),
    ({"rsi14": 20, "volume_ratio": 2}, +0.05, "투매"),
    ({"rsi14": 20, "volume_ratio": None}, 0.0, "특이사항 없음"),
    ({"foreign_net_5d": 1, "institution_net_5d": 1}, +0.10, "순매수"),
    ({"foreign_net_5d": -1, "institution_net_5d": -1}, -0.10, "순매도"),
    ({"foreign_net_5d": 1, "institution_net_5d": -1}, 0.0, "특이사항 없음"),
    ({"foreign_net_5d": 1}, 0.0, "특이사항 없음"),
    ({"orderbook_imbalance": 1.2}, +0.05, "매수잔량 우위"),
    ({"orderbook_imbalance": 0.8}, -0.05, "매도잔량 우위"),
    ({"orderbook_imbalance": 1.0}, 0.0, "특이사항 없음"),
])
def test_local_reviewer_scoring_branches(kw, delta, needle):
    d = LocalReviewer().review(_ctx(**kw))
    assert d.confidence == pytest.approx(0.5 + delta)
    assert d.approved is (0.5 + delta >= 0.5 - 1e-12)
    assert needle in d.reasons[0] and d.source == "local"


def test_local_reviewer_clamps_and_threshold_and_sell():
    worst = _ctx(ret_5d_pct=-20, ret_1d_pct=-9, disparity_ma60=50, drawdown_60d_pct=-50, atr_pct=9,
                 foreign_net_5d=-1, institution_net_5d=-1, orderbook_imbalance=0.1)
    assert LocalReviewer().review(worst).confidence == 0.0
    assert LocalReviewer(threshold=0.6).review(_ctx()).approved is False
    sell = LocalReviewer().review(_ctx(action="SELL", ret_5d_pct=-50))
    assert sell.approved and sell.confidence == 1.0 and "매도" in sell.reasons[0]
    news = LocalReviewer().review(_ctx(action="SELL", news_titles=["평범", "투자경고 지정"]))
    assert not news.approved and "투자경고" in news.reasons[0]  # 악재는 매도라도 먼저 본다


def test_pass_through_and_summary():
    d = PassThroughReviewer().review(_ctx())
    assert d.approved and d.summary() == "[off] 승인 1.00 - 검토 비활성화"
    assert ReviewDecision(False, 0.123, "x").summary() == "[x] 거절 0.12"
    assert ReviewDecision(True, 1, "x", ["a", "b", "c", "d"]).summary().endswith("a; b; c")


def test_create_reviewer_env_details(monkeypatch):
    monkeypatch.setenv("TRADE_REVIEWER", " OFF ")
    assert isinstance(create_reviewer(), PassThroughReviewer)
    monkeypatch.setenv("TRADE_REVIEWER", " Local ")
    monkeypatch.setenv("LOCAL_REVIEW_THRESHOLD", "0.7")
    local = create_reviewer()
    assert isinstance(local, LocalReviewer) and local.threshold == 0.7


# =============================================================================
# 검토 문맥 · 부가 데이터 캐시 · 기록
# =============================================================================

def test_context_with_none_and_short_data():
    empty = build_trade_context("069500", "K", pd.DataFrame(), 100)
    assert empty.as_of == "" and empty.rsi14 is None and empty.ret_1d_pct is None
    one = pd.DataFrame({"date": ["20260929"], "open": [1], "high": [1], "low": [1], "close": [1], "volume": [1]})
    c = build_trade_context("069500", "K", one, 100, position_pct=3.14159)
    assert c.as_of == "20260929" and c.ret_1d_pct is None and c.position_pct == 3.14
    short = daily(n=10).drop(columns=["volume"])
    s = build_trade_context("069500", "K", short, float(short["close"].iloc[-1]),
                            orderbook={"total_bid_volume": 100, "total_ask_volume": 0},
                            investor_flows=pd.DataFrame(), news=[{"title": ""}, {"x": 1}])
    assert s.ret_5d_pct is not None and s.ret_20d_pct is None and s.disparity_ma60 is None
    assert s.volume_ratio is None and s.orderbook_imbalance is None
    assert s.foreign_net_5d is None and s.news_titles == []
    tiny = daily(n=3)
    t = build_trade_context("069500", "K", tiny, float(tiny["close"].iloc[-1]))
    assert t.ret_1d_pct is not None and t.ret_5d_pct is None
    many = build_trade_context("069500", "K", daily(), 1, news=[{"title": f"t{i}"} for i in range(15)])
    assert len(many.news_titles) == 10


def test_context_zero_volume_average_and_helpers():
    df = daily(n=30)
    df["volume"] = 0.0
    assert build_trade_context("069500", "K", df, float(df["close"].iloc[-1])).volume_ratio is None
    assert _pct(None, 1) is None and _pct(1, None) is None and _pct(1, 0) is None
    assert _pct(float("nan"), 1) is None and _pct(110, 100) == 10.0
    assert _round(None) is None and _round(math.inf) is None and _round(float("nan")) is None
    assert _round(1.23456, 3) == 1.235
    assert context_mod._last(None) is None and context_mod._last(pd.Series([], dtype=float)) is None
    assert context_mod._last(pd.Series([1.0, float("nan")])) is None


def test_market_extras_cache_ttl_and_double_checked_hit(monkeypatch):
    now = {"t": 100.0}
    monkeypatch.setattr(context_mod.time, "monotonic", lambda: now["t"])
    calls = []
    cache = MarketExtrasCache(lambda c, e: calls.append(c) or [{"title": "n"}], lambda c, e: None, ttl_sec=10)
    cache.get("069500", "demo")
    now["t"] += 9.9
    cache.get("069500", "demo")
    assert calls == ["069500"]
    now["t"] += 0.1
    cache.get("069500", "demo")
    assert calls == ["069500", "069500"]
    # 잠금을 기다리는 동안 다른 스레드가 채운 경우: 두 번째 확인에서 캐시를 쓴다
    first = {"n": 0}
    real_cached = cache._cached

    def cached_once_miss(code):
        first["n"] += 1
        return None if first["n"] == 1 else real_cached(code)

    monkeypatch.setattr(cache, "_cached", cached_once_miss)
    assert cache.get("069500", "demo") == ([{"title": "n"}], None) and len(calls) == 2


def test_decision_logger_rotation_and_failure(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(review_log, "MAX_BYTES", 10)
    path = tmp_path / "r.jsonl"
    log = DecisionLogger(path)
    ctx = _ctx()
    d = ReviewDecision(True, 0.9, "local", ["x"], latency_ms=1.23456)
    log.write(ctx, d)
    log.write(ctx, d, {"env_dv": "demo"})
    rotated = path.with_name("r.jsonl.1")
    assert rotated.exists() and len(path.read_text(encoding="utf-8").splitlines()) == 1
    rec = json.loads(path.read_text(encoding="utf-8"))
    assert rec["env_dv"] == "demo" and rec["decision"]["latency_ms"] == 1.2
    blocked = tmp_path / "dir_as_file"
    blocked.mkdir()
    with caplog.at_level(logging.ERROR, logger=review_log.__name__):
        DecisionLogger(blocked).write(ctx, d)  # 폴더라 열 수 없음 → 로그만
    assert "검토 로그 기록 실패" in caplog.text


# =============================================================================
# envutil
# =============================================================================

@pytest.mark.parametrize("raw,expected", [(None, "dflt"), ("", "dflt"), ("  ", "dflt"), ("#x", "dflt"),
                                          ("  v  ", "v")])
def test_env_str(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("X_S", raising=False)
    else:
        monkeypatch.setenv("X_S", raw)
    assert envutil.env_str("X_S", "dflt") == expected


@pytest.mark.parametrize("raw,expected", [("1", True), ("TRUE", True), ("Yes", True), ("on", True),
                                          ("0", False), ("false", False), ("NO", False), ("off", False),
                                          ("", True), ("# c", True), ("2", True)])
def test_env_bool_values(monkeypatch, raw, expected):
    monkeypatch.setenv("X_B2", raw)
    assert envutil.env_bool("X_B2", True) is expected


@pytest.mark.parametrize("raw,lo,hi,expected", [
    ("5.5", None, None, 3), ("1e3", None, None, 1000), ("-2", 0, None, 3), ("11", None, 10, 3),
    ("0", 0, 10, 0), ("10", 0, 10, 10), ("1e400", None, None, 3),
])
def test_env_int_edges(monkeypatch, raw, lo, hi, expected):
    monkeypatch.setenv("X_I2", raw)
    assert envutil.env_int("X_I2", 3, lo, hi) == expected


@pytest.mark.parametrize("raw,expected", [("0.25", 0.25), ("-inf", 1.0), ("x", 1.0), ("0.2", 0.2), ("10", 10.0),
                                          ("10.01", 1.0), ("0.19", 1.0)])
def test_env_float_edges(monkeypatch, raw, expected):
    monkeypatch.setenv("X_F2", raw)
    assert envutil.env_float("X_F2", 1.0, 0.2, 10.0) == expected


def test_bot_state_singleton_is_shared():
    from strategy_builder.runtime.state import BOT_STATE as again
    assert again is BOT_STATE


def test_bot_state_snapshot_filters_inside_lock():
    """증분 조건(events_after·equity_after·events_limit)을 잠금 안에서 적용하고 event_seq 는 마지막으로 붙인 seq"""
    from strategy_builder.runtime.state import BotState

    st = BotState(equity_points=10, events=5)
    for i in range(8):
        st.add_event("system", f"e{i}")
        st._equity.append([i, float(i)])
    snap = st.snapshot()
    assert [e["message"] for e in snap["events"]] == ["e7", "e6", "e5", "e4", "e3"] and snap["event_seq"] == 8
    assert len(snap["equity"]) == 8
    assert len(st.snapshot(equity_after=-1)["equity"]) == 8  # 모든 점이 기준보다 뒤
    inc = st.snapshot(events_after=6, equity_after=5, events_limit=1)
    assert [e["message"] for e in inc["events"]] == ["e7"] and inc["equity"] == [[6, 6.0], [7, 7.0]]
    assert st.snapshot(events_after=8, equity_after=7)["events"] == [] and st.snapshot(equity_after=7)["equity"] == []
    inc["events"][0]["message"] = "바꿈"  # 사본이라 내부 상태는 그대로
    assert st.snapshot()["events"][0]["message"] == "e7"
    st.reset()
    assert st.snapshot()["event_seq"] == 0

