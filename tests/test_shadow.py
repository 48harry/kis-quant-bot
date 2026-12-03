"""
섀도(가상) 매매·MFE/MAE·하루 손실 한도 테스트.

- 엔진: MFE/MAE 기록, 공용 가상 체결(simulate_fill)
- ShadowBook: 변형별 가상 체결, 파라미터 교체, 워밍업, 세션 종료 정리
- 집계(shadow_report)·보고서·대시보드 /api/shadow
- main: 가상 청산 기록, 틱 처리 연동(예외 격리), 하루 손실 한도
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import date, datetime

import pytest

import main
from strategy_builder.core.signal import Action
from strategy_builder.runtime import BOT_STATE, BotSettings, SettingsError
from strategy_builder.runtime import log_analysis as la
from strategy_builder.runtime import shadow_report as sr
from strategy_builder.runtime.logfiles import DailyJsonlWriter
from strategy_builder.runtime.presets import (
    PRESETS, SHADOW_CURRENT, SHADOW_FIXED, SHADOW_VOL, SHADOW_VOL_WINDOW_MIN,
    SHADOW_NOREGIME, SHADOW_REGIME, SHADOW_FILTER, SHADOW_NOFILTER, SHADOW_DEFAULT_FILTERS,
    SHADOW_NOSTANCE, SHADOW_STANCE, shadow_variants, variant_label,
)
from strategy_builder.strategies import ScalpEngine, ScalpParams, ShadowBook
from strategy_builder.strategies.scalper import Position, ScalpDecision, Trade, simulate_fill, summarize_trades
from tests.test_safety_fixes import PM, Exec, clock  # noqa: F401 (fixture)
from tests.test_scalper import FLAT, T0, P, feed, run_ticks, scalp_env  # noqa: F401 (fixture)

# ---------------------------------------------------------------------------
# 엔진: MFE / MAE
# ---------------------------------------------------------------------------


def test_trade_records_mfe_and_mae_including_exit_price():
    eng = ScalpEngine(P)
    feed(eng, FLAT)
    eng.confirm_buy(10, 100_000, T0 + 25)
    assert eng.position.low == 100_000
    feed(eng, [100_100, 99_900, 100_050], start=T0 + 26)  # 고점 +0.1%, 저점 -0.1% (청산 조건 없음)
    t = eng.confirm_sell(99_850, T0 + 30, "수동")  # 청산가가 최저가
    assert t.mfe_pct == pytest.approx(0.1) and t.mae_pct == pytest.approx(-0.15)


def test_mfe_mae_legacy_position_without_low_uses_entry():
    eng = ScalpEngine(P)
    eng.position = Position(qty=1, entry=100_000, entry_ts=T0, peak=100_000)  # 예전 형식 (low 없음)
    t = eng.confirm_sell(100_200, T0 + 1, "x")
    assert t.mfe_pct == pytest.approx(0.2) and t.mae_pct == 0.0


def test_add_buy_lowers_low_and_on_tick_starts_low_when_missing():
    eng = ScalpEngine(P)
    eng.position = Position(qty=9, entry=100_000, entry_ts=T0, peak=100_000)
    eng.on_tick(T0 + 1, 100_010)
    assert eng.position.low == 100_010  # 없던 최저가를 첫 틱으로 시작
    eng.confirm_buy(4, 99_990, T0 + 2)  # 추가매수 가격이 더 낮음
    assert eng.position.low == 99_990
    eng.position.low = None
    eng.confirm_buy(2, 100_020, T0 + 3)
    assert eng.position.low == 100_020


def test_summarize_includes_average_mfe_mae():
    trades = [Trade(T0, T0 + 10, 1, 100, 101, "a", 1.0, 0.97, 1.0, mfe_pct=1.5, mae_pct=-0.2),
              Trade(T0, T0 + 20, 1, 100, 99, "b", -1.0, -1.03, -1.0, mfe_pct=0.5, mae_pct=-1.0)]
    s = summarize_trades(trades)
    assert s["avg_mfe_pct"] == 1.0 and s["avg_mae_pct"] == -0.6


# ---------------------------------------------------------------------------
# 공용 가상 체결
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bid,ask,optimistic,buy_px,sell_px", [
    (99_990, 100_010, False, 100_010, 99_990),  # 매수 매도1 / 매도 매수1
    (None, None, False, 100_000, 100_000),      # 호가 없음 → 현재가
    (99_990, 100_010, True, 100_000, 100_000),  # 낙관 → 현재가
])
def test_simulate_fill_prices(bid, ask, optimistic, buy_px, sell_px):
    eng = ScalpEngine(P)
    eng.pending = "BUY"
    assert simulate_fill(eng, ScalpDecision("BUY", 3, 100_000, "r"), T0, 100_000, bid, ask, optimistic) is None
    assert eng.position.entry == buy_px and eng.pending is None
    eng.pending = "SELL"
    t = simulate_fill(eng, ScalpDecision("SELL", 3, 100_000, "청산 사유"), T0 + 5, 100_000, bid, ask, optimistic)
    assert t.exit == sell_px and t.reason == "청산 사유" and eng.position is None


# ---------------------------------------------------------------------------
# 프리셋 변형
# ---------------------------------------------------------------------------


def test_shadow_variants_current_first_then_every_preset_with_same_amount():
    base = replace(ScalpParams(), order_amount=90_000)
    v = shadow_variants(base)
    assert list(v) == ([SHADOW_CURRENT, SHADOW_VOL, SHADOW_REGIME, SHADOW_FILTER, SHADOW_STANCE]
                       + [p.key for p in PRESETS])
    assert v[SHADOW_CURRENT] is base
    assert all(p.order_amount == 90_000 for p in v.values())  # 금액은 운영 설정 그대로
    assert v["reversion"].mode == "reversion"


def test_shadow_variants_compare_the_other_exit_width_mode():
    """현재 설정이 고정 % 면 변동성 폭 변형을, 변동성 폭이면 고정 % 변형을 함께 돌린다 (나머지는 현재 설정 그대로)"""
    fixed = replace(ScalpParams(), take_profit_pct=0.3)
    v = shadow_variants(fixed)
    assert SHADOW_FIXED not in v
    assert v[SHADOW_VOL] == replace(fixed, vol_window_min=SHADOW_VOL_WINDOW_MIN)
    vol = replace(fixed, vol_window_min=10)
    v = shadow_variants(vol)
    assert SHADOW_VOL not in v and v[SHADOW_FIXED] == replace(vol, vol_window_min=0)
    assert all(v[p.key].vol_window_min == 0 for p in PRESETS)  # 프리셋은 고정 % 폭


def test_shadow_variants_keep_non_preset_fields():
    """프리셋 변형도 호가 비용 상한처럼 프리셋 밖 값은 현재 설정 그대로"""
    base = replace(ScalpParams(), max_tick_pct=0.08)
    v = shadow_variants(base)
    assert all(v[p.key].max_tick_pct == 0.08 for p in PRESETS)


def test_shadow_variants_compare_stage1_regime_and_presets_keep_it():
    """1단계 국면이 켜져 있으면 끈 변형, 꺼져 있으면 기본 기준으로 켠 변형. 프리셋 변형도 현재 설정의 국면 값을 그대로 쓴다"""
    on = replace(ScalpParams(), regime_day_pct=0.8, regime_hour_pct=0.4, regime_exit=True)
    v = shadow_variants(on)
    assert SHADOW_REGIME not in v and v[SHADOW_NOREGIME] == replace(on, regime_day_pct=0.0, regime_hour_pct=0.0)
    assert all((v[p.key].regime_day_pct, v[p.key].regime_hour_pct) == (0.8, 0.4) for p in PRESETS)
    v = shadow_variants(replace(on, regime_day_pct=0, regime_hour_pct=0))
    assert SHADOW_NOREGIME not in v
    assert (v[SHADOW_REGIME].regime_day_pct, v[SHADOW_REGIME].regime_hour_pct, v[SHADOW_REGIME].regime_exit) == (1.0, 0.5, True)
    assert variant_label(SHADOW_NOREGIME) == "현재 설정 + 1단계 국면 끔(가상)"
    assert variant_label(SHADOW_REGIME) == "현재 설정 + 1단계 국면 켬(가상)"


def test_shadow_variants_compare_entry_filters():
    off = ScalpParams()  # 엔진 기본: 돌파 1칸·구간 폭 끔·추격 한도 끔
    v = shadow_variants(off)
    assert SHADOW_NOFILTER not in v and v[SHADOW_FILTER] == replace(off, **SHADOW_DEFAULT_FILTERS)
    for on in (replace(off, breakout_min_ticks=3), replace(off, min_range_ticks=4), replace(off, max_chase_pct=0.2)):
        v = shadow_variants(on)
        assert SHADOW_FILTER not in v
        f = v[SHADOW_NOFILTER]
        assert (f.breakout_min_ticks, f.min_range_ticks, f.max_chase_pct) == (1, 0, 0.0)
    assert variant_label(SHADOW_NOFILTER) == "현재 설정 + 진입 필터 끔(가상)"
    assert variant_label(SHADOW_FILTER) == "현재 설정 + 진입 필터 켬(가상)"


def test_shadow_variants_compare_market_stance_and_presets_keep_it():
    """시장 스탠스가 켜져 있으면 끈 변형, 꺼져 있으면 켠 변형 - 매일 켬/끔 비교가 쌓인다. 프리셋 변형은 현재 설정 값 그대로."""
    on = replace(ScalpParams(), stance=True)
    v = shadow_variants(on)
    assert SHADOW_STANCE not in v and v[SHADOW_NOSTANCE] == replace(on, stance=False)
    assert all(v[p.key].stance is True for p in PRESETS)
    v = shadow_variants(replace(on, stance=False))
    assert SHADOW_NOSTANCE not in v and v[SHADOW_STANCE].stance is True
    assert all(v[p.key].stance is False for p in PRESETS)
    assert variant_label(SHADOW_NOSTANCE) == "현재 설정 + 시장 스탠스 끔(가상)"
    assert variant_label(SHADOW_STANCE) == "현재 설정 + 시장 스탠스 켬(가상)"


def test_variant_labels():
    assert variant_label(SHADOW_CURRENT) == "현재 설정(가상)"
    assert variant_label(SHADOW_VOL) == "현재 설정 + 변동성 폭(가상)"
    assert variant_label(SHADOW_FIXED) == "현재 설정 + 고정 폭(가상)"
    assert variant_label("balanced") == next(p.label for p in PRESETS if p.key == "balanced")
    assert variant_label("unknown") == "unknown"


# ---------------------------------------------------------------------------
# ShadowBook
# ---------------------------------------------------------------------------

FAST = replace(P, take_profit_pct=0.3)
SLOW = replace(P, min_imbalance=5.0)  # 매수잔량/매도잔량 = 1 < 5 → 진입 못 함


def _book() -> ShadowBook:
    return ShadowBook({"fast": FAST, "slow": SLOW})


def _feed_book(book, prices, start=T0, bid_off=5, ask_off=5):
    out = []
    for i, px in enumerate(prices):
        out += book.on_tick(start + i, px, 100, 100, px - bid_off, px + ask_off)
    return out


def test_book_fills_each_variant_independently_at_quotes():
    book = _book()
    closed = _feed_book(book, FLAT + [100_100, 100_500])
    assert [k for k, _ in closed] == ["fast"]  # slow 는 진입하지 않음
    t = closed[0][1]
    assert t.entry == 100_105 and t.exit == 100_495 and t.reason.startswith("익절")  # 매도1 매수 / 매수1 매도
    assert book.open_positions() == {}


def test_book_ignores_bad_price_and_close_all_without_ticks():
    book = _book()
    assert book.on_tick(T0, 0) == [] and book.on_tick(T0, None) == []
    assert book.close_all() == []


def test_close_all_sells_open_virtual_positions_at_last_bid():
    book = _book()
    _feed_book(book, FLAT + [100_100, 100_120])
    assert book.open_positions() == {"fast": 9}
    closed = book.close_all("세션 종료")
    assert [(k, t.exit, t.reason) for k, t in closed] == [("fast", 100_115, "세션 종료")]
    assert book.open_positions() == {}


def test_close_all_uses_price_when_no_bid():
    book = ShadowBook({"x": FAST})
    for i, px in enumerate(FLAT + [100_100]):
        book.on_tick(T0 + i, px)
    assert book.close_all()[0][1].exit == 100_100


def test_set_params_keeps_state_adds_and_drops_variants():
    book = _book()
    _feed_book(book, FLAT + [100_100])
    fast = book.engines["fast"]
    new_fast = replace(FAST, take_profit_pct=0.5)
    book.set_params({"fast": new_fast, "extra": P})
    assert book.engines["fast"] is fast and fast.params is new_fast and fast.position is not None
    assert set(book.engines) == {"fast", "extra"}


def test_seed_fills_all_engines():
    book = _book()
    today = datetime.now().replace(hour=0, minute=1, second=0, microsecond=0).timestamp()
    book.seed([(today, 100.0), (today + 60, 101.0)])
    assert all(e._first_ts == today for e in book.engines.values())


# ---------------------------------------------------------------------------
# 집계 (shadow_report)
# ---------------------------------------------------------------------------

TODAY = date.today()


def _write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def _seed_logs(d):
    _write(d / f"shadow-{TODAY.isoformat()}.jsonl", [
        {"variant": "balanced", "code": "069500", "pnl": 500, "net_pct": 0.2, "mfe_pct": 0.3, "mae_pct": -0.1,
         "reason": "익절 +0.30%"},
        {"variant": "balanced", "code": "114800", "pnl": -200, "net_pct": -0.1, "mfe_pct": 0.1, "mae_pct": -0.2,
         "reason": "손절 -0.20%"},
        {"variant": "current", "code": "069500", "pnl": 100, "net_pct": 0.05, "reason": "트레일링 +0.1%"},
        {"variant": "aggressive", "pnl": "bad", "net_pct": None, "reason": ""},  # 숫자 아님·사유 없음
    ])
    _write(d / f"events-{TODAY.isoformat()}.jsonl", [
        {"kind": "order", "side": "SELL", "ok": True, "pnl": 300, "net_pct": 0.1, "mfe_pct": 0.2, "mae_pct": -0.05,
         "code": "069500", "message": "초단타 매도 KODEX 200 9주 @ 100원 +0.10% (+300원) - 트레일링 +0.12%"},
        {"kind": "order", "side": "SELL", "ok": True, "pnl": -50, "net_pct": -0.02, "message": "사유 구분 없음"},
        {"kind": "order", "side": "SELL", "ok": False, "pnl": 0, "message": "실패는 제외"},
        {"kind": "order", "ok": True, "message": "매수는 제외"},
    ])


def test_shadow_summary_groups_variants_and_actual(tmp_path):
    d = tmp_path / "logs"
    _seed_logs(d)
    s = sr.shadow_summary(d, days=1)
    assert s["shadow_days"] == 1 and s["period"]["days"] == 1
    by = {r["key"]: r for r in s["variants"]}
    assert [r["key"] for r in s["variants"]] == ["balanced", "current", "aggressive"]  # 손익 큰 순
    b = by["balanced"]
    assert (b["trades"], b["win_rate"], b["total_pnl"]) == (2, 50.0, 300)
    assert b["avg_net_pct"] == pytest.approx(0.05) and b["avg_mfe_pct"] == 0.2 and b["avg_mae_pct"] == pytest.approx(-0.15)
    assert b["codes"] == ["069500", "114800"] and b["reasons"] == {"익절": 1, "손절": 1}
    assert by["current"]["avg_mfe_pct"] is None and by["current"]["label"] == "현재 설정(가상)"
    assert by["aggressive"]["total_pnl"] == 0 and by["aggressive"]["reasons"] == {"?": 1}
    a = s["actual"]
    assert (a["key"], a["label"], a["trades"], a["total_pnl"]) == ("actual", "실제 체결", 2, 250)
    assert a["reasons"] == {"트레일링": 1, "?": 1} and a["avg_mfe_pct"] == 0.2


def test_shadow_summary_custom_labels_and_empty(tmp_path):
    d = tmp_path / "logs"
    _seed_logs(d)
    s = sr.shadow_summary(d, days=3, labels={"balanced": "B"})
    assert {r["key"]: r["label"] for r in s["variants"]}["balanced"] == "B"
    assert {r["key"]: r["label"] for r in s["variants"]}["current"] == "현재 설정(가상)"  # 없는 key 는 기본 라벨
    assert s["period"]["days"] == 3 and s["shadow_days"] == 1
    empty = sr.shadow_summary(tmp_path / "none", days=0)
    assert empty["variants"] == [] and empty["actual"]["trades"] == 0 and empty["actual"]["win_rate"] == 0.0
    assert empty["period"]["days"] == 1 and sr.render_shadow_markdown(empty) == []


def test_render_shadow_markdown_table(tmp_path):
    d = tmp_path / "logs"
    _seed_logs(d)
    md = "\n".join(sr.render_shadow_markdown(sr.shadow_summary(d)))
    assert "## 프리셋 가상 비교" in md and "| 실제 체결 | 2 |" in md
    assert "+300원" in md and "+0.20% / -0.15%" in md and "| - / - |" in md  # MFE 없는 행은 '-'


def test_analyze_with_shadow_and_report_section(tmp_path):
    d = tmp_path / "logs"
    _seed_logs(d)
    assert "shadow" not in la.analyze(d)  # 폴링 요약에는 없음
    r = la.analyze(d, shadow=True)
    assert r["shadow"]["variants"]
    assert "## 프리셋 가상 비교" in la.render_markdown(r)
    path = la.write_report(d)  # result 없이 → shadow 포함 분석
    assert "## 프리셋 가상 비교" in path.read_text(encoding="utf-8")


def _block(ts, code, name, qty, price, why):
    return {"kind": "signal", "ts": f"{TODAY.isoformat()}T{ts}", "code": code,
            "message": f"초단타 매수 신호 보류 {name} {qty}주 @ {price}원 - {why} (신호: 모멘텀 돌파 {price} > 300초 고가)"}


def _current(entry, code, pnl, net, variant="current"):
    return {"variant": variant, "code": code, "entry_ts": f"{TODAY.isoformat()}T{entry}", "pnl": pnl, "net_pct": net}


def _seed_blocks(d):
    _write(d / f"events-{TODAY.isoformat()}.jsonl", [
        _block("09:19:45", "305720", "KODEX 2차전지산업", 6, "13,355", "뉴스 스탠스 하락 방향"),
        _block("09:51:39", "069500", "KODEX 200", 1, "86,595", "뉴스 스탠스 하락 방향"),
        _block("09:51:40", "069500", "KODEX 200", 1, "86,600", "세션 시작 잔고 확인 전 - 신규 매수 보류"),  # 짝은 앞 신호가 가져감
        _block("10:00:52", "091160", "KODEX 반도체", 1, "105,685", "1주 가격이 주문 상한(100,000원) 초과"),  # 4초 차이
        _block("14:50:05", "091160", "KODEX 반도체", 1, "104,945", "1주 가격이 주문 상한(100,000원) 초과"),
        _block("11:00:00", "069500", "KODEX 200", 1, "86,000", "하루 손실 한도 도달 (오늘 -1,234원)"),  # 시각 순이 아님
        {"kind": "signal", "ts": f"{TODAY.isoformat()}T12:00:00", "code": "069500", "message": "스윙 매수 신호"},
        {"kind": "order", "side": "SELL", "ok": True, "pnl": 1, "message": "초단타 매수 신호 보류 아님"},
    ])
    _write(d / f"shadow-{TODAY.isoformat()}.jsonl", [
        _current("09:19:45", "305720", 606.4, 0.86),
        _current("09:51:41", "069500", -256, -0.25),
        _current("09:58:30", "069500", -61, -0.03),  # 기록되지 않은 보류 (같은 사유 10분에 한 번)
        _current("10:00:56", "091160", -332, -0.28),
        _current("14:50:03", "091160", -321, -0.27),
        _current("11:00:00", "069500", 100, 0.1, variant="balanced"),  # 현재 설정이 아님
        {"variant": "current", "code": "069500", "pnl": 5},  # 진입 시각 없음 - 짝이 되지 않음
    ])


def test_blocked_summary_matches_blocks_to_current_shadow_trades(tmp_path):
    """보류 신호는 같은 종목·±3초 안의 섀도 '현재 설정' 거래 하나와 짝 (시각 순, 거래 하나는 한 번만)."""
    d = tmp_path / "logs"
    _seed_blocks(d)
    b = sr.blocked_summary(d, days=1)
    assert (b["signals"], b["matched"], b["wins"], b["pnl"], b["shadow_trades"]) == (6, 3, 1, 29, 6)
    assert b["period"] == {"start": TODAY.isoformat(), "end": TODAY.isoformat(), "days": 1}
    rows = {r["reason"]: r for r in b["reasons"]}
    assert [r["reason"] for r in b["reasons"]] == [  # 신호 많은 순, 같으면 처음 나온 순
        "뉴스 스탠스 하락 방향", "가격이 주문 상한(100,000원) 초과", "세션 시작 잔고 확인 전 - 신규 매수 보류", "하루 손실 한도 도달"]
    news = rows["뉴스 스탠스 하락 방향"]
    assert (news["signals"], news["matched"], news["wins"], news["pnl"]) == (2, 2, 1, 350)
    assert news["codes"] == [{"code": "305720", "name": "KODEX 2차전지산업", "signals": 1, "matched": 1, "pnl": 606},
                             {"code": "069500", "name": "KODEX 200", "signals": 1, "matched": 1, "pnl": -256}]
    cap = rows["가격이 주문 상한(100,000원) 초과"]
    assert (cap["signals"], cap["matched"], cap["wins"], cap["pnl"]) == (2, 1, 0, -321)
    assert rows["세션 시작 잔고 확인 전 - 신규 매수 보류"]["matched"] == 0
    assert rows["하루 손실 한도 도달"]["codes"] == [
        {"code": "069500", "name": "KODEX 200", "signals": 1, "matched": 0, "pnl": 0}]
    json.dumps(b)  # analyze --json 으로 나간다


def test_blocked_summary_empty_and_unparsable_time(tmp_path):
    empty = sr.blocked_summary(tmp_path / "none", days=0)
    assert (empty["signals"], empty["matched"], empty["reasons"], empty["period"]["days"]) == (0, 0, [], 1)
    assert sr.render_blocked_markdown(empty) == []
    d = tmp_path / "logs"
    bad = _block("09:00:00", "069500", "KODEX 200", 1, "1", "뉴스 스탠스 하락 방향") | {"ts": "?"}
    _write(d / f"events-{TODAY.isoformat()}.jsonl", [bad])
    _write(d / f"shadow-{TODAY.isoformat()}.jsonl", [_current("09:00:00", "069500", 10, 0.1)])
    b = sr.blocked_summary(d)
    assert (b["signals"], b["matched"], b["shadow_trades"]) == (1, 0, 1)  # 시각을 모르면 짝 없이 센다


def test_render_blocked_markdown_table(tmp_path):
    d = tmp_path / "logs"
    _seed_blocks(d)
    md = "\n".join(sr.render_blocked_markdown(sr.blocked_summary(d)))
    assert "## 매수 보류 신호 (섀도 대조)" in md and "10분에 한 번" in md
    assert "| 보류 사유 | 신호 | 섀도 짝 | 짝 중 이익 | 섀도 손익 | 종목 (짝/신호 · 손익) |" in md
    assert "| 뉴스 스탠스 하락 방향 | 2 | 2 | 1 | +350원 | KODEX 2차전지산업 1/1 +606원, KODEX 200 1/1 -256원 |" in md
    assert "| 하루 손실 한도 도달 | 1 | 0 | 0 | +0원 | KODEX 200 0/1 |" in md  # 짝 없으면 손익 생략
    assert "| 합계 | 6 | 3 | 1 | +29원 | |" in md
    assert "- 섀도 현재 설정 거래 6건 중 보류 신호와 짝 3건" in md


def test_analyze_with_shadow_includes_blocked_section(tmp_path):
    d = tmp_path / "logs"
    _seed_blocks(d)
    assert "blocked" not in la.analyze(d)  # 폴링 요약에는 없음
    r = la.analyze(d, shadow=True)
    assert r["blocked"]["signals"] == 6
    md = la.render_markdown(r)
    assert md.index("## 프리셋 가상 비교") < md.index("## 매수 보류 신호 (섀도 대조)")
    _write(d / f"events-{TODAY.isoformat()}.jsonl", [])
    assert "## 매수 보류 신호" not in la.render_markdown(la.analyze(d, shadow=True))  # 보류가 없으면 절도 없음


def test_note_buy_block_event_matches_report_contract(monkeypatch):
    """main 의 보류 이벤트 문구 = 보고서 정규식 계약. 보고서 설명의 '10분에 한 번' 은 BUY_BLOCK_NOTE_SEC."""
    assert main.BUY_BLOCK_NOTE_SEC == 600
    c = _client(Exec(PM()))
    c._note_buy_block(ScalpDecision("BUY", 1, 105_685, "모멘텀 돌파 105,685 > 300초 고가 105,655 (2칸)"), 105_685,
                      "1주 가격이 주문 상한(100,000원) 초과", 1_000.0)
    ev = [e for e in BOT_STATE.snapshot()["events"] if e["kind"] == "signal"][-1]
    m = sr._RE_BLOCK.match(ev["message"])
    assert (m.group("name"), m.group("qty"), m.group("why")) == ("KODEX 200", "1", "1주 가격이 주문 상한(100,000원) 초과")
    assert ev["code"] == "069500" and sr._block_reason(m.group("why")) == "가격이 주문 상한(100,000원) 초과"


# ---------------------------------------------------------------------------
# main: 기록·틱 연동
# ---------------------------------------------------------------------------

_TRADE = Trade(T0, T0 + 30, 9, 100_105.5, 100_495, "익절 +0.39%", 0.39, 0.36, 3246.0, mfe_pct=0.4, mae_pct=-0.01)


def test_record_shadow_writes_row(tmp_path, monkeypatch):
    w = DailyJsonlWriter(tmp_path, "shadow", 30)
    monkeypatch.setattr(main, "_shadow_writer", w)
    main.record_shadow("069500", "KODEX 200", "balanced", _TRADE)
    w.close()
    row = json.loads(next(tmp_path.glob("shadow-*.jsonl")).read_text(encoding="utf-8"))
    assert row["variant"] == "balanced" and row["name"] == "KODEX 200" and row["pnl"] == 3246.0
    assert row["entry"] == 100_105.5 and row["mfe_pct"] == 0.4 and row["entry_ts"].endswith("10:00:00")


def test_record_shadow_without_writer_and_write_error(monkeypatch, caplog):
    monkeypatch.setattr(main, "_shadow_writer", None)
    main.record_shadow("069500", "K", "x", _TRADE)  # 아무것도 안 함

    class Broken:
        def write_line(self, line):
            raise OSError("disk full")

    monkeypatch.setattr(main, "_shadow_writer", Broken())
    with caplog.at_level(logging.ERROR, logger="main"):
        main.record_shadow("069500", "K", "x", _TRADE)
    assert "섀도 매매 기록 실패" in caplog.text


@pytest.fixture
def recorded(monkeypatch):
    rows = []
    monkeypatch.setattr(main, "record_shadow", lambda code, name, variant, trade: rows.append((code, variant, trade)))
    return rows


def _client(ex):
    return main.SignalClient("069500", "KODEX 200", ex, main.KillSwitch(ex), None)


def test_tick_feeds_shadow_and_records_virtual_exits(clock, recorded):  # noqa: F811
    c = _client(Exec(PM(fresh=[0, 0, 9, 9])))
    assert list(c.shadow.engines) == list(shadow_variants(main.SCALP_PARAMS))
    run_ticks(c, clock, FLAT + [100_100, 100_450])
    assert (SHADOW_CURRENT, "069500") in {(v, code) for code, v, _ in recorded}  # 현재 설정 가상도 같은 틱으로 청산
    cur = next(t for _, v, t in recorded if v == SHADOW_CURRENT)
    assert cur.entry == 100_105 and cur.exit == 100_445  # 가상은 호가 체결 (실제는 현재가 가정)
    assert c.scalper.trades[0].entry == 100_100


def test_shadow_disabled_skips_and_close_shadow_noop(clock, recorded, monkeypatch):  # noqa: F811
    monkeypatch.setattr(main, "SHADOW_ENABLED", False)
    c = _client(Exec(PM(fresh=[0, 0, 9, 9])))
    run_ticks(c, clock, FLAT + [100_100, 100_450])
    c.close_shadow()
    assert recorded == [] and all(e._last_ts is None for e in c.shadow.engines.values())


def test_shadow_absent_for_swing(monkeypatch, recorded):
    monkeypatch.setattr(main, "STRATEGY", "swing_rsi")
    c = _client(Exec(PM()))
    assert c.shadow is None
    c._on_tick_shadow(T0, 100, {}, None, None)
    c.close_shadow()
    assert recorded == []


def test_settings_change_rebuilds_shadow_params(clock, recorded, monkeypatch):  # noqa: F811
    c = _client(Exec(PM()))
    run_ticks(c, clock, FLAT[:3])
    before = c.shadow.engines[SHADOW_CURRENT]
    new = replace(P, take_profit_pct=0.9)
    monkeypatch.setattr(main, "SCALP_PARAMS", new)
    run_ticks(c, clock, FLAT[:1])
    assert c.shadow.engines[SHADOW_CURRENT] is before and before.params is new and c._shadow_base is new


def test_shadow_exception_is_contained_and_logged_once(clock, monkeypatch, caplog):  # noqa: F811
    c = _client(Exec(PM(fresh=[0, 0, 9, 9])))

    def boom(*a, **k):
        raise RuntimeError("shadow bug")

    monkeypatch.setattr(c.shadow, "on_tick", boom)
    with caplog.at_level(logging.ERROR, logger="main"):
        run_ticks(c, clock, FLAT + [100_100, 100_450])
    assert caplog.text.count("섀도 매매 처리 예외") == 1
    assert [a for a in c.executor.calls] == [Action.BUY, Action.SELL]  # 실제 매매는 영향 없음


def test_shadow_runs_even_when_real_tick_processing_raises(clock, recorded, monkeypatch):  # noqa: F811
    c = _client(Exec(PM()))

    def boom(*args):
        raise RuntimeError("reconcile bug")

    monkeypatch.setattr(c, "_reconcile_scalp", boom)
    with pytest.raises(RuntimeError):
        c.on_tick(100_000, {"bid_prices": [99_995], "ask_prices": [100_005]})
    assert c.shadow.engines[SHADOW_CURRENT]._last_ts is not None


def test_close_shadow_records_session_end(clock, recorded):  # noqa: F811
    c = _client(Exec(PM(fresh=[0, 0])))
    run_ticks(c, clock, FLAT + [100_100, 100_120])
    c.close_shadow()
    reasons = {v: t.reason for _, v, t in recorded}
    assert reasons.get(SHADOW_CURRENT) == "세션 종료"


def test_warm_up_with_shadow_disabled_seeds_only_live_engine(monkeypatch):
    from strategy_builder.core import data_fetcher

    now = datetime.now().replace(second=0, microsecond=0)
    bars = [(now, 100.0)]
    monkeypatch.setattr(data_fetcher, "get_intraday_minutes", lambda c, e, **kw: bars)
    monkeypatch.setattr(main, "STRATEGY", "scalp")
    monkeypatch.setattr(main, "SCALP_PARAMS", ScalpParams())  # 추세 필터 있음 → 워밍업 필요
    monkeypatch.setattr(main, "SHADOW_ENABLED", False)
    c = main.SignalClient("069500", "K", Exec(PM()), None)
    main.warm_up_scalper(c)
    assert all(e._last_ts is None for e in c.shadow.engines.values())


# ---------------------------------------------------------------------------
# 하루 손실 한도
# ---------------------------------------------------------------------------


@pytest.fixture
def loss_env(clock, monkeypatch):  # noqa: F811
    monkeypatch.setattr(main, "_loss_limit_day", None)
    return clock


def _lose(c, amount):
    c.scalper._day = c.scalper._day or "x"
    c.scalper._pnl_today = -amount


def test_daily_loss_limit_off_by_default_and_not_reached(loss_env, monkeypatch):
    c = _client(Exec(PM()))
    _lose(c, 10**9)
    assert c._daily_loss_hit() is None  # 0 = 끔
    monkeypatch.setattr(main, "DAILY_LOSS_LIMIT", 5_000)
    _lose(c, 4_999)
    assert c._daily_loss_hit() is None


def test_daily_loss_limit_blocks_buys_across_stocks_and_warns_once(loss_env, monkeypatch, caplog):
    monkeypatch.setattr(main, "DAILY_LOSS_LIMIT", 5_000)
    a = _client(Exec(PM(fresh=0)))
    b = main.SignalClient("114800", "KODEX 인버스", a.executor, a.kill_switch, None)
    monkeypatch.setattr(main, "_active_clients", {"069500": a, "114800": b})
    _lose(a, 3_000)
    _lose(b, 2_000)  # 합계 -5,000 = 한도
    flagged = []
    monkeypatch.setattr(BOT_STATE, "_notifier", lambda ev, flag: flag and flagged.append(ev["message"]))
    with caplog.at_level(logging.WARNING, logger="main"):
        d, why, wait = a._scalp_buy_block(ScalpDecision("BUY", 9, 100_000, "r"), 100_000, {}, 100_005)
        d2, why2, _ = b._scalp_buy_block(ScalpDecision("BUY", 9, 1_000, "r"), 1_000, {}, 1_001)
    assert d is None and d2 is None and wait == 600
    assert why == "하루 손실 한도 도달 (오늘 -5,000원)" and why2 == why
    assert caplog.text.count("하루 손실 한도 도달") == 1  # 경고는 하루 한 번
    events = [e["message"] for e in BOT_STATE.snapshot()["events"] if "하루 손실 한도" in e["message"]]
    assert len(events) == 1 and "보유분 청산은 계속" in events[0]
    assert flagged == events  # 외부 알림(디스코드)으로도 한 번


def test_daily_loss_limit_stops_entries_but_not_exits(loss_env, monkeypatch):
    monkeypatch.setattr(main, "DAILY_LOSS_LIMIT", 1_000)
    ex = Exec(PM(fresh=[0, 0, 9, 9]))
    c = _client(ex)
    run_ticks(c, loss_env, FLAT + [100_100])  # 매수 (한도 전)
    _lose(c, 2_000)
    run_ticks(c, loss_env, [100_450])  # 익절 매도는 막지 않는다
    assert ex.calls == [Action.BUY, Action.SELL]
    _lose(c, 2_000)  # (익절 이익이 더해졌으므로 다시 한도 아래로)
    run_ticks(c, loss_env, [100_450] * 15 + [100_600])  # 쿨다운 뒤 새 돌파 → 한도로 막힘
    assert ex.calls == [Action.BUY, Action.SELL]
    assert c.scalper.last_block.startswith("하루 손실 한도 도달")


def test_daily_loss_limit_rewarns_on_new_day(loss_env, monkeypatch):
    monkeypatch.setattr(main, "DAILY_LOSS_LIMIT", 1)
    monkeypatch.setattr(main, "_loss_limit_day", date(2000, 1, 1))
    c = _client(Exec(PM()))
    _lose(c, 5)
    c._daily_loss_hit()
    assert main._loss_limit_day == date.today()


# ---------------------------------------------------------------------------
# 설정·대시보드
# ---------------------------------------------------------------------------


def test_settings_fields_apply_and_validate(monkeypatch):
    s = BotSettings.from_dict({"daily_loss_limit": 30_000, "shadow_presets": False})
    s.apply(main)
    assert main.DAILY_LOSS_LIMIT == 30_000 and main.SHADOW_ENABLED is False
    with pytest.raises(SettingsError, match="하루 손실 한도"):
        BotSettings.from_dict({"daily_loss_limit": -1})
    assert BotSettings().daily_loss_limit == 0 and BotSettings().shadow_presets is True
    BotSettings().apply(main)


def test_api_shadow(client, tmp_path, monkeypatch):
    d = tmp_path / "logs"
    monkeypatch.setenv("LOG_DIR", str(d))
    _seed_logs(d)
    r = client.get("/api/shadow?days=500").json()
    assert r["period"]["days"] == 90 and r["variants"][0]["key"] == "balanced" and r["actual"]["trades"] == 2
    assert client.get("/api/shadow?days=0").json()["period"]["days"] == 1


def test_api_log_report_includes_shadow(client, tmp_path, monkeypatch):
    d = tmp_path / "logs"
    monkeypatch.setenv("LOG_DIR", str(d))
    _seed_logs(d)
    assert "## 프리셋 가상 비교" in client.post("/api/log-report").json()["markdown"]


def test_settings_api_roundtrip_new_fields(client):
    body = client.get("/api/settings").json()["settings"]
    assert body["daily_loss_limit"] == 0 and body["shadow_presets"] is True
    body.update(daily_loss_limit=20_000, shadow_presets=False)
    saved = client.put("/api/settings", json=body).json()["settings"]
    assert saved["daily_loss_limit"] == 20_000 and saved["shadow_presets"] is False
    assert main.DAILY_LOSS_LIMIT == 20_000 and main.SHADOW_ENABLED is False
    BotSettings().apply(main)


def test_shadow_filter_variant_only_in_momentum_and_uses_settings_defaults():
    v = shadow_variants(ScalpParams(mode="reversion"))
    assert SHADOW_FILTER not in v and SHADOW_NOFILTER not in v  # reversion 에선 current 와 똑같아 의미 없음
    d = BotSettings()
    assert SHADOW_DEFAULT_FILTERS == {"breakout_min_ticks": d.scalp_breakout_min_ticks,
                                      "min_range_ticks": d.scalp_min_range_ticks, "max_chase_pct": d.scalp_max_chase_pct}
