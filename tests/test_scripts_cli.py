"""
CLI 스크립트(scripts/*.py) main() 테스트

각 스크립트의 main() 을 sys.argv 를 바꿔 직접 부른다. 입력 파일·로그 폴더는 모두 tmp_path 이고,
KIS 네트워크 호출은 없다(검토기는 off/local). 실제 .env 를 읽지 않도록
dotenv.load_dotenv 를 no-op 으로 바꾸고, 스크립트가 직접 바꾸는 os.environ 은 테스트 후 되돌린다.
"""

from __future__ import annotations

import io
import json
import math
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

import scripts.analyze_logs as al
import scripts.review_backtest as rb
import scripts.scalp_backtest as sb

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _restore_environ(monkeypatch):
    """스크립트가 os.environ 을 직접 바꾸므로(KIS_ENV 등) 테스트 후 원래대로 되돌린다. .env 는 읽지 않는다."""
    import dotenv

    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


def _argv(monkeypatch, prog: str, *args: str) -> None:
    monkeypatch.setattr(sys, "argv", [prog, *args])


# =============================================================================
# scalp_backtest
# =============================================================================

BASE = datetime(2026, 9, 29, 10, 0, 0)
# 재생은 봇 설정 기본값에서 시작한다 - 엔진 동작만 보는 테스트는 진입 필터·국면을 끈다
NO_FILTERS = ["breakout_min_ticks=1", "max_chase_pct=0", "regime_day_pct=0", "regime_hour_pct=0"]
FAST = ["--set", "fast_sec=2", "slow_sec=5", "breakout_sec=5", "trend_sec=0", "min_imbalance=0",
        "cooldown_sec=1", "max_hold_sec=30", *NO_FILTERS]


def _tick_rows(n: int = 120, code: str = "069500", start: float = 100_000.0) -> list[dict]:
    """꾸준히 오르다(돌파 진입) 급락(손절)하는 틱 - 호가·잔량 포함"""
    rows = []
    top = n - 20 if n >= 40 else n
    for i in range(n):
        px = start + i * 10 if i < top else start + top * 10 - (i - top) * 60
        rows.append({"ts": (BASE + timedelta(seconds=i)).isoformat(), "code": code, "price": px,
                     "bid_vol": 500, "ask_vol": 100, "bid1": px, "ask1": px + 5})
    return rows


def _write_ticks(path: Path, rows: list[dict], extra_lines: tuple[str, ...] = ()) -> Path:
    with path.open("w", encoding="utf-8") as f:
        for line in extra_lines:
            f.write(line + "\n")
        for r in rows:
            f.write(json.dumps(r) + "\n")
    return path


def test_ticks_from_jsonl_skips_broken_missing_and_other_codes(tmp_path):
    rows = _tick_rows(3)
    p = _write_ticks(tmp_path / "t.jsonl", rows, extra_lines=(
        "not json", "", "null", json.dumps({"code": "069500", "price": 1}),  # ts 누락
        json.dumps({"ts": "bad-date", "code": "069500", "price": 1}),
        json.dumps({"ts": BASE.isoformat(), "code": "069500", "price": "abc"}),
        json.dumps({"ts": BASE.isoformat(), "code": "229200", "price": 14_000}),
        json.dumps({"ts": BASE.isoformat(), "code": "069500", "price": 99_000}),  # 호가 없음 → None
    ))
    got = list(sb.ticks_from_jsonl(str(p), "069500"))
    assert len(got) == 4
    assert got[0][1] == 99_000 and got[0][2:] == (None, None, None, None)
    assert got[1][1:] == (100_000.0, 500, 100, 100_000, 100_005)
    assert len(list(sb.ticks_from_jsonl(str(p), None))) == 5  # 코드 필터 없으면 다른 종목도


def test_scalp_main_ticks_with_trades_output(tmp_path, monkeypatch, capsys):
    p = _write_ticks(tmp_path / "t.jsonl", _tick_rows() + _tick_rows(5, code="229200", start=14_000))
    _argv(monkeypatch, "scalp_backtest", "--ticks", str(p), "--code", "069500", "--trades", *FAST)
    sb.main()
    out = capsys.readouterr().out
    assert "틱 120개 (10:00:00 ~ 10:01:59)" in out
    assert "주 100,0" in out and "원 (MFE +" in out and "% / MAE " in out and "%) [" in out  # 거래 목록 줄
    assert "avg_mfe_pct" in out and "avg_mae_pct" in out  # 요약 표
    assert "trades" in out and "청산사유" in out


def test_scalp_main_position_left_open_is_closed_at_data_end(tmp_path, monkeypatch, capsys):
    rows = [r for r in _tick_rows(60)]  # 오르기만 함 → 보유 중 데이터 끝
    rows = [{**r, "price": 100_000 + i * 10, "bid1": 100_000 + i * 10, "ask1": 100_005 + i * 10}
            for i, r in enumerate(rows)]
    p = _write_ticks(tmp_path / "t.jsonl", rows)
    _argv(monkeypatch, "scalp_backtest", "--ticks", str(p), "--trades", "--set", "fast_sec=2", "slow_sec=5",
          "breakout_sec=5", "trend_sec=0", "min_imbalance=0", "max_hold_sec=1000", "take_profit_pct=50",
          "trailing_pct=50", "trail_activate_pct=50", "min_tp_ticks=0", *NO_FILTERS)
    sb.main()
    assert "데이터 종료" in capsys.readouterr().out


def test_scalp_run_optimistic_and_missing_quotes_fill_at_price():
    ticks = [(BASE.timestamp() + i, 100_000.0 + i * 10, None, None, None, None) for i in range(40)]
    from strategy_builder.strategies.scalper import ScalpParams
    p = ScalpParams(fast_sec=2, slow_sec=5, breakout_sec=5, trend_sec=0, min_imbalance=0, max_hold_sec=1000,
                    take_profit_pct=50, trailing_pct=50, trail_activate_pct=50, min_tp_ticks=0)
    eng = sb.run(ticks, p, optimistic=False)
    assert eng.trades and eng.trades[-1].exit == ticks[-1][1]  # 호가 없음 → 현재가
    eng2 = sb.run([(t[0], t[1], 1, 1, t[1] - 5, t[1] + 5) for t in ticks], p, optimistic=True)
    assert eng2.trades and eng2.trades[0].entry == eng.trades[0].entry  # optimistic → 현재가 체결


def test_scalp_main_bars_and_grid(tmp_path, monkeypatch, capsys):
    n = 40
    bars = pd.DataFrame({
        "t": ["083000"] + [f"10{m:02d}00" for m in range(n)] + ["200000"],
        "open": [1] + [100_000 + m * 30 for m in range(n - 5)] + [101_200] * 5 + [1],
        "high": [1] + [100_050 + m * 30 for m in range(n - 5)] + [101_250] * 5 + [1],
        "low": [1] + [99_980 + m * 30 for m in range(n - 5)] + [100_500] * 5 + [1],
        "close": [1] + [100_030 + m * 30 for m in range(n - 5)] + [100_600] * 5 + [1],  # 끝 5봉은 음봉
    })
    p = tmp_path / "bars.csv"
    bars.to_csv(p, index=False)
    _argv(monkeypatch, "scalp_backtest", "--bars", str(p), "--date", "2026-09-29", "--trades",
          # 봇 기본 설정의 돌파 필터를 꺼야 10시대 봉에서 거래가 난다
          "--set", "trend_sec=0", "min_imbalance=0", "max_chase_pct=0", "breakout_min_ticks=1",
          "--grid", "take_profit_pct=0.15,0.3", "max_adds=0,1.0")
    sb.main()
    out = capsys.readouterr().out
    assert f"틱 {n * 4}개 (10:00:00 ~ 10:{n - 1}:45)" in out  # 정규장 밖 2봉 제외
    table = out.splitlines()[1:]
    rows = [ln.split() for ln in table if ln.strip().startswith(("0.15", "0.3", "0.30"))]
    assert len(rows) == 4 and all(int(r[2]) > 0 for r in rows)  # 2x2 조합, 모두 거래가 있다
    assert len({r[2] for r in rows}) > 1  # 익절 폭에 따라 결과가 달라진다 (조합이 실제로 적용됨)
    assert "주 " not in out  # 실행이 여러 번이면 거래 목록을 찍지 않는다


def test_scalp_main_preset_and_optimistic(tmp_path, monkeypatch, capsys):
    p = _write_ticks(tmp_path / "t.jsonl", _tick_rows())
    _argv(monkeypatch, "scalp_backtest", "--ticks", str(p), "--preset", "aggressive", "--optimistic",
          "--set", "mode=reversion", "trend_hold=on")
    sb.main()
    out = capsys.readouterr().out
    assert "틱 120개" in out and "win_rate" in out


def test_scalp_main_compare_presets(tmp_path, monkeypatch, capsys):
    from strategy_builder.runtime.presets import PRESETS
    p = _write_ticks(tmp_path / "t.jsonl", _tick_rows())
    _argv(monkeypatch, "scalp_backtest", "--ticks", str(p), "--compare-presets", "--trades")
    sb.main()
    out = capsys.readouterr().out
    for pr in PRESETS:
        assert pr.key in out
    assert "원 [" not in out  # 여러 실행 → 거래 목록 없음


def test_scalp_main_profile_reads_saved_settings(tmp_path, monkeypatch, capsys):
    from strategy_builder.runtime import BotSettings
    from strategy_builder.runtime import settings as settings_mod

    monkeypatch.setenv("KIS_ENV", "real")
    f = tmp_path / "bot_settings.json"
    monkeypatch.setattr(settings_mod, "DEFAULT_PATH", f)
    BotSettings.from_dict({"scalp_take_profit_pct": 0.77}).save(f)
    seen = {}
    real_run = sb.run

    def spy(ticks, params, *rest):
        seen["tp"] = params.take_profit_pct
        return real_run(ticks, params, *rest)

    monkeypatch.setattr(sb, "run", spy)
    p = _write_ticks(tmp_path / "t.jsonl", _tick_rows(30))
    _argv(monkeypatch, "scalp_backtest", "--ticks", str(p), "--profile", "demo")
    sb.main()
    assert seen["tp"] == 0.77 and os.environ["KIS_ENV"] == "demo"
    capsys.readouterr()


@pytest.mark.parametrize("extra, msg", [
    (["--set", "take_profit_pct"], "key=value 형식이 아닙니다"),
    (["--set", "nope=1"], "알 수 없는 파라미터: nope"),
    (["--set", "take_profit_pct=abc"], "take_profit_pct 값이 숫자가 아닙니다"),
    (["--grid", "stop_loss_pct=0.1,x"], "stop_loss_pct 값이 숫자가 아닙니다"),
    (["--grid", "bogus=1,2"], "알 수 없는 파라미터: bogus"),
])
def test_scalp_main_bad_parameters_exit_with_message(tmp_path, monkeypatch, capsys, extra, msg):
    p = _write_ticks(tmp_path / "t.jsonl", _tick_rows(10))
    _argv(monkeypatch, "scalp_backtest", "--ticks", str(p), *extra)
    with pytest.raises(SystemExit) as e:
        sb.main()
    assert msg in str(e.value.code)


def test_scalp_main_missing_file_is_argparse_error(tmp_path, monkeypatch, capsys):
    _argv(monkeypatch, "scalp_backtest", "--ticks", str(tmp_path / "none.jsonl"))
    with pytest.raises(SystemExit) as e:
        sb.main()
    assert e.value.code == 2 and "파일이 없습니다" in capsys.readouterr().err


def test_scalp_main_no_ticks_exits(tmp_path, monkeypatch):
    p = _write_ticks(tmp_path / "t.jsonl", _tick_rows(3, code="229200"))
    _argv(monkeypatch, "scalp_backtest", "--ticks", str(p), "--code", "069500")
    with pytest.raises(SystemExit, match="틱이 없습니다"):
        sb.main()


def test_scalp_main_requires_one_source(monkeypatch, capsys):
    _argv(monkeypatch, "scalp_backtest")
    with pytest.raises(SystemExit) as e:
        sb.main()
    assert e.value.code == 2


def test_scalp_main_single_code_reads_compressed_day_by_old_name(tmp_path, monkeypatch, capsys):
    """7일 지나 압축된 틱 파일을 예전 이름(.jsonl)으로 줘도 읽는다 (예전엔 시작 전 파일 확인에서 거절했다)."""
    import gzip
    rows = _tick_rows()
    with gzip.open(tmp_path / "ticks-2026-09-29.jsonl.gz", "wt", encoding="utf-8") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)
    _argv(monkeypatch, "scalp_backtest", "--ticks", str(tmp_path / "ticks-2026-09-29.jsonl"), "--code", "069500", *FAST)
    sb.main()
    assert "틱 120개" in capsys.readouterr().out


# ---- 여러 종목 동시 재생 (--all-codes, 시장 국면·시장 스탠스 주입) ---------------------------------------------

from dataclasses import replace  # noqa: E402
from datetime import date  # noqa: E402

from strategy_builder.strategies.scalper import ScalpParams  # noqa: E402

DAY0 = "2026-09-29"
# 엔진 동작만 보는 빠른 설정 (국면·진입 필터 끔) - 꾸준히 오르면 돌파 매수, 급락하면 손절
PF = ScalpParams(fast_sec=2, slow_sec=5, breakout_sec=5, trend_sec=0, min_imbalance=0, cooldown_sec=1,
                 max_hold_sec=30, order_amount=1_000_000)


def _tk(prices: list, start: float = BASE.timestamp(), spread: float = 5) -> list:
    """가격열 → 1초 간격 Tick (호가·잔량 포함)."""
    return [(start + i, float(px), 500, 100, float(px), float(px) + spread) for i, px in enumerate(prices)]


RISE_FALL = [r["price"] for r in _tick_rows()]  # 돌파 매수 뒤 손절
REF_CRASH = [97_000] * 120  # 전일 종가 100,000 대비 −3% (급락)


def test_run_market_crash_blocks_other_code_only_when_stance_on():
    """기준 종목이 급락이면 켬일 때만 다른 종목 매수를 막는다. 거래에는 진입 시점 기준 종목 등급이 붙는다."""
    day = sb.MarketDay(DAY0, {"069500": _tk(REF_CRASH), "229200": _tk(RISE_FALL)}, prev_close=100_000, prev_src="일봉")
    off = sb.run_market(day, PF, "069500")
    assert off.trades and {c for c, _, _ in off.trades} == {"229200"} and {g for _, _, g in off.trades} == {"급락"}
    assert (off.path, off.ref_day_pct, off.prev_src) == (["급락"], -3.0, "일봉")
    on = sb.run_market(day, replace(PF, stance=True), "069500")
    assert on.trades == [] and on.engines["229200"].last_block == "시장 스탠스 급락 (전일 대비 -3.00%)"


def test_run_market_injection_mirrors_live():
    """실시간과 같은 주입: 기준 종목은 시장 국면 없이 자기 스탠스, 다른 종목은 기준 종목 국면·스탠스, 인버스는 스탠스 없음."""
    ref = _tk([98_500] + [97_000] * 30)  # 첫 틱이 시가 → −1.52% 일간 하락, 전일 대비 −3% 급락
    day = sb.MarketDay(DAY0, {"069500": ref, "229200": _tk([100_000] * 31), "114800": _tk([1_000] * 31)},
                       prev_close=100_000)
    e = sb.run_market(day, replace(PF, regime_day_pct=1.0, stance=True), "069500").engines
    assert e["069500"].regime and e["069500"].market_regime is None
    # 기준 종목은 그 틱에 계산한 자기 값 (실시간 main 과 같음 - `self_stance`)
    assert e["069500"].self_stance and e["069500"].market_stance == e["069500"].stance
    assert e["069500"].stance.grade == "급락"
    assert e["229200"].market_regime == e["069500"].regime and e["229200"].market_stance is e["069500"].stance
    assert e["114800"].market_regime == e["069500"].regime and e["114800"].market_stance is None


def test_run_market_ref_uses_grade_of_its_own_tick():
    """기준 종목 자신은 그 틱의 자기 등급으로 진입 수량을 정한다 (실시간 main 과 같음): 약세(-1.1%)에서 돌파 틱이 -0.4% 로
    올라 보합으로 풀린 그 틱에 ×1 로 10주 - 예전엔 한 틱 앞의 약세(×0.75)로 7주를 샀다 (2026-10-30 리뷰)."""
    day = sb.MarketDay(DAY0, {"069500": _tk([98_900] * 10 + [99_600] * 3)}, prev_close=100_000)
    res = sb.run_market(day, replace(PF, stance=True), "069500")
    assert [(c, t.qty, g) for c, t, g in res.trades] == [("069500", 10, "보합")]


def test_run_market_inverse_by_name_like_live():
    """인버스 판별은 실시간과 같은 종목명 규칙(`applies_to`) - 짝 표에 없는 인버스(252670)도 이름으로 가린다
    (예전 재생은 짝 표의 코드 2개만 인버스로 봤다). 이름을 주지 않으면 후보 목록 이름(114800 KODEX 인버스 등)."""
    names = {"069500": "KODEX 200", "252670": "KODEX 200선물인버스2X", "229200": "KODEX 코스닥150"}
    day = sb.MarketDay(DAY0, {"069500": _tk([97_000] * 31), "252670": _tk([1_000] * 31),
                              "229200": _tk([100_000] * 31)}, prev_close=100_000)
    e = sb.run_market(day, replace(PF, stance=True), "069500", names=names).engines
    assert e["252670"].market_stance is None and e["229200"].market_stance is e["069500"].stance
    assert sb.DEFAULT_NAMES["114800"] == "KODEX 인버스"


def test_run_market_never_holds_both_paired_codes():
    """짝 종목(정방향 ↔ 인버스)은 main 처럼 동시에 들지 않는다 - 한쪽이 보유·주문 중이면 다른 쪽 매수는 5초 대기
    (예전 재생은 둘 다 사서 거래 수·손익이 실제보다 컸다). 기본 짝은 알려진 인버스 짝, 명시 짝도 대칭으로."""
    day = sb.MarketDay(DAY0, {"229200": _tk(RISE_FALL), "251340": _tk(RISE_FALL)})

    def overlap(res: "sb.MarketResult") -> bool:
        """두 종목 거래 중 보유 기간이 겹치는 것이 있는지."""
        a = [t for c, t, _ in res.trades if c == "229200"]
        b = [t for c, t, _ in res.trades if c == "251340"]
        return any(x.entry_ts < y.exit_ts and y.entry_ts < x.exit_ts for x in a for y in b)

    paired = sb.run_market(day, PF, "069500")
    assert paired.trades and not overlap(paired)
    assert overlap(sb.run_market(day, PF, "069500", pairs={}))
    assert sb.replay_pairs({"229200": "091160"}) == {"229200": "091160", "091160": "229200",
                                                     "069500": "114800", "114800": "069500"}


def test_run_market_days_keeps_no_engines(capsys):
    """여러 날 재생은 결과에 엔진을 남기지 않는다 - 날 × 조합 × 종목 엔진이 쌓여 1년 재생이 메모리를 다 쓰지 않게.
    이름을 모르는 코드(인버스인지 모름)는 처음 볼 때 한 번 알린다."""
    days = [sb.MarketDay(d, {"229200": _tk(RISE_FALL), "999999": _tk([1_000] * 5)}) for d in (DAY0, "2026-09-30")]
    (res,) = sb.run_market_days(iter(days), [({}, PF)], "069500", 0.0, False)
    assert res[0].trades and all(r.engines == {} for r in res)
    assert capsys.readouterr().out.count("종목명 모름: 999999") == 1


def test_run_market_without_ref_is_neutral_and_cap_mirrors_main():
    """기준 종목이 없으면 국면·스탠스 없이(중립, 등급 '없음'). --cap 은 main 의 1회 주문 상한처럼 수량을 줄이고,
    1주도 안 되면 300초 대기(그 사이 매수 없음)."""
    day = sb.MarketDay(DAY0, {"229200": _tk(RISE_FALL)})
    full = sb.run_market(day, replace(PF, stance=True), "069500")
    assert full.trades[0][1].qty == 9 and full.trades[0][2] == "없음" and full.path == [] and full.ref_day_pct is None
    assert sb.run_market(day, PF, "069500", cap=150_000).trades[0][1].qty == 1
    assert sb.run_market(day, PF, "069500", cap=50_000).trades == []


def _daily_close_csv(path: Path, rows: list) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("date,open,high,low,close,volume\n" + "".join(f"{d},1,1,1,{c},1\n" for d, c in rows),
                    encoding="utf-8")
    return path


def _bars_file(path: Path, closes: list) -> Path:
    """09:00 부터 1분 간격 봉 (시가=고가=저가=종가=값) + 15:30 봉(마지막 값)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["t,open,high,low,close,volume,acml_tr_pbmn"]
    for i, c in enumerate(closes):
        lines.append(f"{9 + i // 60:02d}{i % 60:02d}00,{c},{c},{c},{c},1,1")
    lines.append(f"153000,{closes[-1]},{closes[-1]},{closes[-1]},{closes[-1]},1,1")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_prev_close_order_and_coverage(tmp_path):
    """전일 종가: 일봉 CSV → 전날 1분봉 → 전 틱 파일의 마지막 값(근사) → 없음. 모두 쓰려는 날이 전 거래일일 때만."""
    daily = _daily_close_csv(tmp_path / "daily" / "069500.csv", [(20261015, 87_025), (20261016, 88_750)]).parent
    (daily / "names.csv").write_text("code,name\n069500,KODEX 200\n", encoding="utf-8")  # 일봉이 아닌 파일은 건너뛴다
    (daily / "empty.csv").write_text("", encoding="utf-8")
    bars = _bars_file(tmp_path / "bars" / "069500-20261019.csv", [89_000, 89_900]).parent
    data = sb.MarketData(daily)
    assert data.prev_close("069500", date(2026, 10, 16), [bars]) == (87_025.0, "일봉")
    assert data.prev_close("069500", date(2026, 10, 19), [bars]) == (88_750.0, "일봉")  # 월요일
    assert data.prev_close("069500", date(2026, 10, 20), [bars]) == (89_900.0, "분봉")
    near = (date(2026, 10, 20), 90_100.0, "152959")
    assert data.prev_close("069500", date(2026, 10, 21), [bars], near) == (90_100.0, "틱(근사 15:29)")
    assert data.prev_close("069500", date(2026, 10, 22), [bars], near) == (None, "없음")  # 10/21 을 모름
    assert sb.MarketData(None).prev_close("069500", date(2026, 10, 19)) == (None, "없음")
    assert data.prev_close("229200", date(2026, 10, 19), [bars]) == (None, "없음")  # 그 종목 파일 없음
    assert data.prev_close("069500", date(2026, 10, 15)) == (None, "없음")  # 첫 행 앞
    nope = tmp_path / "nope"
    assert sb.MarketData(nope).prev_close("069500", date(2026, 10, 20), [nope]) == (None, "없음")
    assert data.daily_open("069500", date(2026, 10, 16)) == 1.0 and data.daily_open("069500", date(2026, 10, 17)) is None


def test_prev_close_skips_zero_and_after_hours_values(tmp_path):
    """0 이하 종가(일봉)와 정규장 봉이 없는 1분봉 파일(15:30 뒤 봉뿐)은 쓰지 않고 다음 출처로 넘어간다."""
    daily = _daily_close_csv(tmp_path / "daily" / "069500.csv", [(20261015, 87_025), (20261016, 0)]).parent
    bars = tmp_path / "bars"
    bars.mkdir()
    (bars / "069500-20261016.csv").write_text("t,open,high,low,close\n160000,88000,88000,88000,88000\n", encoding="utf-8")
    near = (date(2026, 10, 16), 88_100.0, "152959")
    assert sb.MarketData(daily).prev_close("069500", date(2026, 10, 19), [bars], near) == (88_100.0, "틱(근사 15:29)")


def test_bars_prev_close_checks_the_file_it_uses(tmp_path):
    """전날 1분봉 파일만 빠졌으면(다른 종목엔 그날 파일이 있음) 더 앞 날의 종가를 쓰지 않는다 - 예전엔 폴더의 가장 새 파일만
    보고 10/20 종가를 10/23 의 전일 종가로 썼다 (2026-10-30 리뷰). 다른 종목에도 없는 평일은 휴장일로 보고, 확인할 다른
    자료가 없으면 쓰지 않는다."""
    bars = tmp_path / "bars"
    for d in ("20261020", "20261023"):
        _bars_file(bars / f"069500-{d}.csv", [90_000])
    for d in ("20261020", "20261021", "20261022", "20261023"):
        _bars_file(bars / f"229200-{d}.csv", [10_000])
    assert sb.MarketData(None).prev_close("069500", date(2026, 10, 23), [bars]) == (None, "없음")
    assert sb.MarketData(None).prev_close("069500", date(2026, 10, 21), [bars]) == (90_000.0, "분봉")
    for d in ("20261021", "20261022"):  # 어느 종목에도 없는 평일 = 휴장일
        (bars / f"229200-{d}.csv").unlink()
    assert sb.MarketData(None).prev_close("069500", date(2026, 10, 23), [bars]) == (90_000.0, "분봉")
    only = tmp_path / "only"  # 기준 종목 파일뿐이면 휴장인지 빠진 것인지 모른다
    for d in ("20261020", "20261023"):
        _bars_file(only / f"069500-{d}.csv", [90_000])
    assert sb.MarketData(None).prev_close("069500", date(2026, 10, 23), [only]) == (None, "없음")


def test_daily_prev_close_checks_the_row_it_uses(tmp_path):
    """일봉 CSV 도 쓰는 행(day 앞 마지막 행)이 전 거래일인지 본다 - 그날 행만 빠진 CSV(다른 종목 CSV 에는 있음)의 더 앞 종가를
    쓰지 않는다 (예전엔 CSV 의 마지막 날짜만 봤다). 다른 일봉에도 없는 평일(10/09 한글날)은 휴장일."""
    daily = tmp_path / "daily"
    _daily_close_csv(daily / "069500.csv", [(20261007, 100), (20261008, 101), (20261013, 103), (20261014, 104)])
    _daily_close_csv(daily / "229200.csv", [(20261007, 1), (20261008, 1), (20261012, 1), (20261013, 1), (20261014, 1)])
    data = sb.MarketData(daily)
    assert data.prev_close("069500", date(2026, 10, 13)) == (None, "없음")  # 10/12 행이 빠짐 → 10/08 종가 안 씀
    assert data.prev_close("069500", date(2026, 10, 12)) == (101.0, "일봉")  # 10/09 휴장
    assert data.prev_close("069500", date(2026, 10, 14)) == (103.0, "일봉")


def test_tick_prev_close_only_near_the_close(tmp_path):
    """전 틱 파일의 마지막 기준 종목 틱은 15:00 이후일 때만 전일 종가 근사로 쓴다 - 봇이 11:00 에 멈춘 날의 장중 가격을 다음 날
    전일 종가로 쓰지 않게 (2026-10-30 리뷰). 출처에 그 틱 시각을 적는다. 사이 평일은 다른 자료로 휴장일이 확인될 때만."""
    data = sb.MarketData(None)
    late, early = (date(2026, 10, 20), 90_100.0, "152959"), (date(2026, 10, 20), 90_100.0, "110000")
    assert data.prev_close("069500", date(2026, 10, 21), [], late) == (90_100.0, "틱(근사 15:29)")
    assert data.prev_close("069500", date(2026, 10, 21), [], early) == (None, "없음")
    daily = _daily_close_csv(tmp_path / "daily" / "229200.csv", [(20261008, 1), (20261012, 1)]).parent
    holiday = (date(2026, 10, 8), 101.0, "153000")  # 목 → 월 (금요일 한글날 - 다른 일봉에 없음)
    assert sb.MarketData(daily).prev_close("069500", date(2026, 10, 12), [], holiday) == (101.0, "틱(근사 15:30)")
    assert data.prev_close("069500", date(2026, 10, 12), [], holiday) == (None, "없음")  # 확인할 자료 없음


def test_tick_days_find_prev_close_in_any_bars_folder(tmp_path):
    """시가·워밍업(`find_bars`)처럼 전일 종가도 1분봉 폴더 후보를 모두 본다 - 틱 폴더/bars 가 있어도 기준 종목 전날 파일이
    없으면 ../real/bars 에서 찾는다 (예전엔 있는 첫 폴더만 봤다)."""
    demo = tmp_path / "demo"
    demo.mkdir()
    p = _two_code_day(demo / "ticks-2026-10-21.jsonl", "2026-10-21")
    _bars_file(demo / "bars" / "229200-20261021.csv", [10_000])
    _bars_file(tmp_path / "real" / "bars" / "069500-20261020.csv", [90_000])
    (day,) = sb.iter_tick_days(sb.tick_day_files([str(p)]), "069500", None, None)
    assert (day.prev_close, day.prev_src) == (90_000.0, "분봉")
    assert sb.bars_dirs(str(p)) == [demo / "bars", tmp_path / "real" / "bars"]


def test_tick_days_no_anchor_starts_from_first_tick(tmp_path):
    """--no-anchor 는 여러 종목 재생에서도 시가·워밍업을 채우지 않는다 (전일 종가는 그대로 찾는다)."""
    real = tmp_path / "real"
    real.mkdir()
    p = _two_code_day(real / "ticks-2026-10-19.jsonl", "2026-10-19")
    _bars_file(real / "bars" / "229200-20261019.csv", [99_500] * 60)
    files = sb.tick_day_files([str(p)])
    (anchored,) = sb.iter_tick_days(files, "069500", None, None)
    assert anchored.anchors["229200"][0] == 99_500
    (bare,) = sb.iter_tick_days(files, "069500", None, None, anchor=False)
    assert bare.anchors == {}


def _two_code_day(path: Path, day: str, ref_px: int = 97_000, start: str = "10:00:00") -> Path:
    """기준 종목(069500, 종일 ref_px)과 돌파 후 손절하는 229200 이 섞인 하루 틱 파일 (start 부터 2분)."""
    base = datetime.fromisoformat(f"{day}T{start}")
    rows = []
    for i, (a, b) in enumerate(zip([ref_px] * len(RISE_FALL), RISE_FALL, strict=True)):
        t = (base + timedelta(seconds=i)).isoformat()
        rows.append({"ts": t, "code": "069500", "price": a, "bid_vol": 500, "ask_vol": 100, "bid1": a, "ask1": a + 5})
        rows.append({"ts": t, "code": "229200", "price": b, "bid_vol": 500, "ask_vol": 100, "bid1": b, "ask1": b + 5})
    return _write_ticks(path, rows)


def test_scalp_main_all_codes_days_grid_and_grades(tmp_path, monkeypatch, capsys):
    """--all-codes: 여러 날 틱 파일(글롭)을 날마다 함께 재생 - 날짜별 줄·등급별 표·조합별 요약. 끔은 사고 켬은 막는다."""
    real = tmp_path / "real"
    real.mkdir()
    _two_code_day(real / "ticks-2026-10-19.jsonl", "2026-10-19", start="15:00:00")  # 일봉 전일 종가 100,000 대비 −3%
    _two_code_day(real / "ticks-2026-10-20.jsonl", "2026-10-20", 94_000)  # 전날 15:01 마지막 틱 97,000 대비 −3.09%
    daily = _daily_close_csv(tmp_path / "daily" / "069500.csv", [(20261016, 100_000)]).parent
    _argv(monkeypatch, "scalp_backtest", "--all-codes", "--ticks", str(real / "ticks-2026-10-*.jsonl"),
          "--daily-dir", str(daily), "--per-day", "--grid", "stance=0,1", *FAST)
    sb.main()
    out = capsys.readouterr().out
    assert "2026-10-19" in out and "2026-10-20" in out and "일봉" in out and "틱(근사 15:01)" in out
    assert "급락" in out and "worst_day" in out and "up_day_pnl" in out
    summary = [ln.split() for ln in out.splitlines() if ln.strip().startswith(("0 ", "1 ", "False", "True"))]
    assert len(summary) == 2 and int(summary[0][1]) > 0 and int(summary[1][1]) == 0  # 끔은 거래, 켬은 막힘


def test_scalp_main_all_codes_anchor_monday_dedupe_and_leftover(tmp_path, monkeypatch, capsys):
    """분봉이 있는 종목은 시가·워밍업으로 시작하고, 월요일 전일 종가는 금요일 틱(근사), 같은 날 원본·압축본은 원본,
    코드 없는 줄은 버리고, 데이터 끝에 남은 포지션은 마지막 틱에서 정리한다. 상한이 넉넉하면 수량 그대로."""
    import gzip
    real = tmp_path / "real"
    real.mkdir()
    _two_code_day(real / "ticks-2026-10-16.jsonl", "2026-10-16", 100_000, start="15:00:00")  # 금요일
    base = datetime.fromisoformat("2026-10-19T10:00:00")  # 월요일: 기준 97,000 = 금요일 마지막 100,000 대비 −3%
    rows = []
    for i in range(60):
        t, px = (base + timedelta(seconds=i)).isoformat(), 100_000 + i * 10
        rows.append({"ts": t, "code": "069500", "price": 97_000, "bid_vol": 500, "ask_vol": 100,
                     "bid1": 97_000, "ask1": 97_005})
        rows.append({"ts": t, "code": "229200", "price": px, "bid_vol": 500, "ask_vol": 100, "bid1": px, "ask1": px + 5})
    _write_ticks(real / "ticks-2026-10-19.jsonl", rows, extra_lines=(json.dumps({"ts": base.isoformat(), "price": 1}),))
    with gzip.open(real / "ticks-2026-10-19.jsonl.gz", "wt", encoding="utf-8") as f:
        f.write(json.dumps(rows[0]) + "\n")  # 같은 날 압축본은 무시 (원본 우선)
    _bars_file(real / "bars" / "229200-20261019.csv", [99_500] * 60)  # 09:00~09:59 → 시가·첫 틱 이전 분봉 60개
    _argv(monkeypatch, "scalp_backtest", "--all-codes", "--ticks", str(real / "ticks-2026-10-1*.jsonl"),
          "--daily-dir", str(tmp_path / "none"), "--cap", "10000000", "--per-day", "--trades",
          "--set", "fast_sec=2", "slow_sec=5", "breakout_sec=5", "trend_sec=0", "min_imbalance=0", "max_hold_sec=1000",
          "take_profit_pct=50", "trailing_pct=50", "trail_activate_pct=50", "min_tp_ticks=0", *NO_FILTERS)
    sb.main()
    out = capsys.readouterr().out
    assert "2026-10-16: 전일 종가 없음" in out and "틱(근사 15:01)" in out and "-3.00" in out
    assert "데이터 종료" in out and "[급락]" in out


def test_scalp_main_all_codes_trades_listing(tmp_path, monkeypatch, capsys):
    """실행이 하나면 --trades 가 종목·진입 시점 등급과 함께 거래를 찍는다."""
    p = _two_code_day(tmp_path / "ticks-2026-10-19.jsonl", "2026-10-19")
    _argv(monkeypatch, "scalp_backtest", "--all-codes", "--ticks", str(p), "--daily-dir", str(tmp_path / "none"),
          "--trades", *FAST)
    sb.main()
    out = capsys.readouterr().out
    assert "229200" in out and "[없음]" in out and "전일 종가 없음" in out


def test_scalp_main_bars_days_runs_each_day(tmp_path, monkeypatch, capsys):
    """--bars-days: 1분봉 폴더의 날짜 범위를 날마다 여러 종목으로 재생 (봉마다 4틱 근사, 전일 종가는 일봉 CSV)."""
    bars = tmp_path / "bars"
    rise = [100_000 + m * 30 for m in range(35)] + [100_600] * 5
    for d in ("20260929", "20260930", "20261005"):
        _bars_file(bars / f"069500-{d}.csv", [97_000] * 40)
        _bars_file(bars / f"229200-{d}.csv", rise)
    (bars / "names-list.csv").write_text("code,name\n", encoding="utf-8")  # 이름 규칙에 안 맞는 파일은 무시
    daily = _daily_close_csv(tmp_path / "daily" / "069500.csv", [(20260928, 100_000), (20260929, 97_000), (20260930, 97_000)])
    _argv(monkeypatch, "scalp_backtest", "--all-codes", "--bars-days", str(bars), "--from", "2026-09-29",
          "--to", "2026-09-30", "--daily-dir", str(daily.parent), "--per-day",
          "--set", "trend_sec=0", "min_imbalance=0", "max_chase_pct=0", "breakout_min_ticks=1", "regime_day_pct=0",
          "regime_hour_pct=0")
    sb.main()
    out = capsys.readouterr().out
    assert "2026-09-29" in out and "2026-09-30" in out and "2026-10-05" not in out
    assert "-3.00" in out and "0.00" in out  # 첫날 전일 대비 −3%, 다음 날 보합


@pytest.mark.parametrize("args, msg", [
    (["--bars-days", "x", "--from", "2026-09-29", "--to", "2026-09-30"], "--all-codes"),
    (["--all-codes", "--bars-days", "x"], "--from"),
    (["--ticks", "a.jsonl", "b.jsonl"], "--all-codes"),
    (["--all-codes", "--bars", "x.csv"], "--bars"),
    (["--all-codes", "--ticks", "a.jsonl", "--fill", "maker"], "maker"),
])
def test_scalp_main_all_codes_argument_errors(tmp_path, monkeypatch, capsys, args, msg):
    """여러 종목 재생 인자 조합 오류는 argparse 오류(종료 코드 2)와 안내 문구."""
    monkeypatch.chdir(tmp_path)
    _argv(monkeypatch, "scalp_backtest", *args)
    with pytest.raises(SystemExit) as e:
        sb.main()
    assert e.value.code == 2 and msg in capsys.readouterr().err


@pytest.mark.parametrize("extra", [["--set", "stance=1"], ["--grid", "stance=0,1"]])
def test_scalp_main_single_code_rejects_stance(tmp_path, monkeypatch, capsys, extra):
    """단일 종목 재생은 기준 종목 등급을 넣지 않아 시장 스탠스 켬/끔이 같은 결과다 - 같은 줄 둘을 조용히 찍지 않고
    --all-codes 를 안내하는 오류 (2026-10-30 리뷰)."""
    p = _write_ticks(tmp_path / "t.jsonl", _tick_rows(10))
    _argv(monkeypatch, "scalp_backtest", "--ticks", str(p), *extra)
    with pytest.raises(SystemExit) as e:
        sb.main()
    assert e.value.code == 2 and "--all-codes" in capsys.readouterr().err


def test_scalp_main_single_code_notes_stance_from_settings(tmp_path, monkeypatch, capsys):
    """저장된 설정이 시장 스탠스를 켰어도 단일 종목 재생에는 들어가지 않는다고 알린다 (결과는 그대로 찍는다)."""
    from strategy_builder.runtime import BotSettings
    monkeypatch.setattr(sb, "BotSettings", lambda: BotSettings.from_dict({"scalp_stance": True}))
    p = _write_ticks(tmp_path / "t.jsonl", _tick_rows())
    _argv(monkeypatch, "scalp_backtest", "--ticks", str(p), "--code", "069500", *FAST)
    sb.main()
    out = capsys.readouterr().out
    assert "시장 스탠스" in out and "--all-codes" in out and "trades" in out


def test_scalp_main_all_codes_no_files_exits(tmp_path, monkeypatch):
    """글롭에 맞는 틱 파일이 없으면 종료."""
    _argv(monkeypatch, "scalp_backtest", "--all-codes", "--ticks", str(tmp_path / "ticks-*.jsonl"))
    with pytest.raises(SystemExit, match="틱 파일이 없습니다"):
        sb.main()


def test_cast_types():
    from strategy_builder.runtime import BotSettings
    from strategy_builder.strategies.scalper import ScalpParams
    p = ScalpParams()
    q = BotSettings().scalp_params()  # 설정에서 온 float 필드는 int 값(slow_sec=60 등)일 수 있다
    assert sb.cast(q, "cooldown_sec", "0.5") == 0.5 and sb.cast(q, "fast_sec", "0.5") == 0.5
    assert sb.cast(q, "slow_sec", "1.5") == 1.5 and isinstance(sb.cast(q, "max_adds", "2"), int)
    assert sb.cast(p, "mode", "reversion") == "reversion"
    assert sb.cast(p, "trend_hold", "YES") is True and sb.cast(p, "trend_hold", "0") is False
    assert sb.cast(p, "max_adds", "3.0") == 3 and isinstance(sb.cast(p, "max_adds", "3.0"), int)
    assert sb.cast(p, "stop_loss_pct", "0.2") == 0.2


# =============================================================================
# analyze_logs
# =============================================================================

def _seed_logs(d: Path, day: str = "2026-09-28") -> Path:
    d.mkdir(parents=True, exist_ok=True)
    (d / f"bot-{day}.jsonl").write_text(
        json.dumps({"ts": f"{day}T10:00:00", "level": "INFO", "logger": "main", "msg": "시작"}) + "\n",
        encoding="utf-8")
    (d / f"errors-{day}.jsonl").write_text(
        json.dumps({"ts": f"{day}T10:00:01", "level": "ERROR", "logger": "main", "msg": "KIS 요청 실패 x",
                    "where": "main.f:1"}) + "\n", encoding="utf-8")
    (d / f"events-{day}.jsonl").write_text(
        json.dumps({"ts": f"{day}T10:00:02", "kind": "system", "msg": "봇 시작"}) + "\n", encoding="utf-8")
    return d


def test_analyze_logs_json_does_not_write(tmp_path, monkeypatch, capsys):
    d = _seed_logs(tmp_path / "lg")
    _argv(monkeypatch, "analyze_logs", "--log-dir", str(d), "--date", "2026-09-28", "--days", "2", "--json")
    al.main()
    data = json.loads(capsys.readouterr().out)
    assert data["period"]["end"] == "2026-09-28" and "levels" in data
    assert data["feed"]["ticks"] == 0 and "reject_rate" in data["feed"]  # 시세 수집 상태도 담는다
    assert not (d / "reports").exists()


def test_analyze_logs_writes_report_in_log_dir(tmp_path, monkeypatch, capsys):
    d = _seed_logs(tmp_path / "lg")
    _argv(monkeypatch, "analyze_logs", "--log-dir", str(d), "--date", "2026-09-28")
    al.main()
    out = capsys.readouterr().out
    rep = d / "reports" / "report-2026-09-28.md"
    assert rep.is_file() and f"보고서 저장: {rep}" in out
    assert "## 시세 수집 상태" in rep.read_text(encoding="utf-8")


def _seed_day_sections(d: Path, day: str = "2026-09-28") -> None:
    """자산배분·오버나잇 기록 한 줄씩 (보고서 끝 절이 붙는 날)."""
    (d / f"alloc-{day}.jsonl").write_text(json.dumps(
        {"kind": "result", "status": "none", "budget": 1, "equity": 1, "held": {}, "target": {}}) + "\n",
        encoding="utf-8")
    (d / f"overnight-{day}.jsonl").write_text(json.dumps(
        {"kind": "result", "side": "SELL", "status": "none"}) + "\n", encoding="utf-8")


def test_analyze_logs_keeps_alloc_and_overnight_sections(tmp_path, monkeypatch, capsys):
    # 2026-11-19: 점검이 analyze_logs 로 세션 종료 보고서를 덮어써 '자산배분' 절이 사라졌다
    d = _seed_logs(tmp_path / "lg")
    _seed_day_sections(d)
    _argv(monkeypatch, "analyze_logs", "--log-dir", str(d), "--date", "2026-09-28")
    al.main()
    out = capsys.readouterr().out
    md = (d / "reports" / "report-2026-09-28.md").read_text(encoding="utf-8")
    for text in (md, out):
        assert text.count("## 자산배분") == 1 and text.count("## 오버나잇") == 1
        assert text.index("## 시세 수집 상태") < text.index("## 자산배분") < text.index("## 오버나잇")


def test_analyze_logs_multi_day_report_has_no_day_sections(tmp_path, monkeypatch, capsys):
    d = _seed_logs(tmp_path / "lg")
    _seed_day_sections(d)
    _argv(monkeypatch, "analyze_logs", "--log-dir", str(d), "--date", "2026-09-28", "--days", "2")
    al.main()
    capsys.readouterr()
    md = (d / "reports" / "report-2026-09-27_2026-09-28.md").read_text(encoding="utf-8")
    assert "## 자산배분" not in md and "## 오버나잇" not in md  # 하루치 절이라 하루 보고서에만


def test_analyze_logs_defaults_to_LOG_DIR(tmp_path, monkeypatch, capsys):
    d = tmp_path / "logs"  # conftest 의 LOG_DIR
    assert os.environ["LOG_DIR"] == str(d)
    _argv(monkeypatch, "analyze_logs")
    al.main()
    assert list((d / "reports").glob("report-*.md"))
    capsys.readouterr()


def test_analyze_logs_env_uses_logs_env_under_root(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(al, "ROOT", tmp_path)
    _seed_logs(tmp_path / "logs" / "real")
    _argv(monkeypatch, "analyze_logs", "--env", "real", "--date", "2026-09-28", "--json")
    al.main()
    assert json.loads(capsys.readouterr().out)["log_dir"].endswith("real")


@pytest.mark.parametrize("args, msg", [
    (["--date", "2026/09/28"], "--date 는 YYYY-MM-DD"),
    (["--days", "0"], "--days 는 1 이상"),
    (["--days", "x"], "invalid int"),
])
def test_analyze_logs_bad_args(tmp_path, monkeypatch, capsys, args, msg):
    _argv(monkeypatch, "analyze_logs", *args)
    with pytest.raises(SystemExit) as e:
        al.main()
    assert e.value.code == 2 and msg in capsys.readouterr().err
    assert not (tmp_path / "logs").exists()  # 인자 오류면 아무 폴더도 만들지 않는다


def test_analyze_logs_missing_log_dir_creates_nothing(tmp_path, monkeypatch, capsys):
    missing = tmp_path / "typo"
    _argv(monkeypatch, "analyze_logs", "--log-dir", str(missing))
    with pytest.raises(SystemExit) as e:
        al.main()
    assert e.value.code == 2 and "로그 폴더가 없습니다" in capsys.readouterr().err
    assert not missing.exists()


def test_analyze_logs_env_missing_dir_creates_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(al, "ROOT", tmp_path)
    _argv(monkeypatch, "analyze_logs", "--env", "demo")
    with pytest.raises(SystemExit):
        al.main()
    assert "로그 폴더가 없습니다" in capsys.readouterr().err
    assert not (tmp_path / "logs").exists()


def test_analyze_logs_day_report_runs_without_kis_config(tmp_path):
    # 2026-11-20 코드 리뷰: 하루 보고서의 오버나잇 절이 overnight → alloc_runner → data_fetcher → kis_auth 를 끌어와, KIS 설정이
    # 없는 곳(worktree·새 클론·로그만 옮긴 PC)에서 FileNotFoundError 로 죽었다. conftest 의 가짜 kis_auth 가 가리므로 새 프로세스로.
    # day_sections 가 절마다 예외를 한 줄 안내로 막고, 실패한 import 는 sys.modules 에서 빠지므로 종료 코드·절 제목·sys.modules
    # 로는 못 잡는다(검증에서 되돌려 봐도 통과했다) - import 시도 자체와 절 내용을 본다
    d = _seed_logs(tmp_path / "lg")
    _seed_day_sections(d)
    (tmp_path / "no-config").mkdir()
    env = {**os.environ, "KIS_CONFIG_DIR": str(tmp_path / "no-config"), "PYTHONIOENCODING": "utf-8"}
    run = ("import runpy, sys\n"
           "tried = []\n"
           "class Spy:\n"
           "    def find_spec(self, name, path=None, target=None):\n"
           "        if name in ('kis_auth', 'strategy_builder.core.data_fetcher'):\n"
           "            tried.append(name)\n"
           "        return None\n"
           "sys.meta_path.insert(0, Spy())\n"
           "script = sys.argv[1]\n"
           "sys.argv = [script, *sys.argv[2:]]\n"
           "runpy.run_path(script, run_name='__main__')\n"
           "print('KIS imports tried:', tried)\n")
    done = subprocess.run([sys.executable, "-c", run, str(ROOT / "scripts" / "analyze_logs.py"), "--log-dir", str(d),
                           "--date", "2026-09-28"], capture_output=True, text=True, encoding="utf-8", env=env,
                          cwd=tmp_path, timeout=120)
    assert done.returncode == 0, done.stderr
    assert "KIS imports tried: []" in done.stdout, done.stderr
    md = (d / "reports" / "report-2026-09-28.md").read_text(encoding="utf-8")
    assert "## 자산배분\n\n- 계획 없음" in md and "- 재조정 [none]: 예산 1원, 자산 1원" in md
    assert "## 오버나잇\n\n- 아침 매도: 팔 것 없음" in md
    assert "절을 만들지 못했습니다" not in md and "Traceback" not in done.stderr


def test_analyze_logs_relative_log_dir_is_from_cwd(tmp_path, monkeypatch, capsys):
    # 2026-11-20 코드 리뷰: 폴더 검사는 지금 폴더 기준, 분석·저장은 프로젝트 루트 기준이라 저장소 밖에서 상대 경로를 주면
    # 다른 폴더를 분석해 '🟢 특이사항 없음' 빈 보고서를 냈다
    from strategy_builder.runtime import logfiles

    monkeypatch.setattr(logfiles, "PROJECT_ROOT", tmp_path / "proj")  # 루트 기준으로 잘못 풀어도 tmp 안에만 만들게
    d = _seed_logs(tmp_path / "a" / "lg")
    (tmp_path / "a" / "b").mkdir()
    monkeypatch.chdir(tmp_path / "a" / "b")
    _argv(monkeypatch, "analyze_logs", "--log-dir", str(Path("..") / "lg"), "--date", "2026-09-28")
    al.main()
    capsys.readouterr()
    assert "KIS 요청 실패 x" in (d / "reports" / "report-2026-09-28.md").read_text(encoding="utf-8")  # 그 폴더의 오류
    assert not (tmp_path / "lg").exists()  # 루트 기준 폴더에 reports/ 를 만들지 않는다


def test_analyze_logs_json_survives_cp949_stdout(tmp_path, monkeypatch):
    # 2026-11-20 코드 리뷰: Windows 에서 --json 출력을 파이프·리다이렉트하면 stdout 이 cp949 라 제안 문구의 이모지에서
    # UnicodeEncodeError 로 죽었다 (마크다운 출력만 UTF-8 로 바꿨다)
    (tmp_path / "lg").mkdir()
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp949"))
    _argv(monkeypatch, "analyze_logs", "--log-dir", str(tmp_path / "lg"), "--date", "2026-09-28", "--json")
    al.main()
    sys.stdout.flush()
    assert json.loads(raw.getvalue().decode("utf-8"))["suggestions"] == ["🟢 특이사항 없음"]


# =============================================================================
# review_backtest
# =============================================================================

def _daily_csv(path: Path, n: int = 200, header: bool = True, dashes: bool = False) -> Path:
    df = rb.synthetic(n, seed=3)
    if dashes:
        df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
    df.to_csv(path, index=False, header=header)
    return path


def test_load_csv_header_and_headerless(tmp_path):
    a = rb.load_csv(str(_daily_csv(tmp_path / "a.csv")))
    b = rb.load_csv(str(_daily_csv(tmp_path / "b.csv", header=False, dashes=True)))
    assert len(a) == len(b) == 200 and list(a.columns) == ["date", "open", "high", "low", "close", "volume"]
    assert a["date"].iloc[0] == b["date"].iloc[0] == "20230102"


def test_load_csv_drops_non_numeric_rows_and_sorts(tmp_path):
    p = tmp_path / "c.csv"
    p.write_text("date,open,high,low,close,volume,extra\n"
                 "20230104,1,2,0.5,1.5,10,x\n20230103,1,2,0.5,x,10,y\n20230102,1,2,0.5,1.2,10,z\n",
                 encoding="utf-8")
    df = rb.load_csv(str(p))
    assert list(df["date"]) == ["20230102", "20230104"]


def test_review_main_synthetic_local_with_out_csv(tmp_path, monkeypatch, capsys):
    out = tmp_path / "sub" / "res.csv"
    _argv(monkeypatch, "review_backtest", "--synthetic", "--reviewer", "local", "--rsi", "35", "--max-calls", "12",
          "--out", str(out))
    rb.main()
    text = capsys.readouterr().out
    assert "데이터 750봉" in text and "검토기 local" in text
    assert "전체 신호" in text and "승인" in text and "거절" in text
    res = pd.read_csv(out, encoding="utf-8-sig")
    assert len(res) > 0 and {"approved", "fwd_5d_pct", "fwd_20d_pct"} <= set(res.columns)
    assert f"신호별 결과 저장: {out}" in text


def test_review_main_off_with_max_calls(tmp_path, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "dotenv", None)  # python-dotenv 미설치여도 돈다
    _argv(monkeypatch, "review_backtest", "--synthetic", "--reviewer", "off", "--rsi", "40", "--max-calls", "3")
    rb.main()
    text = capsys.readouterr().out
    assert "검토기 off, 신호 3건" in text and "[경고]" not in text


def test_review_main_csv_no_signals(tmp_path, monkeypatch, capsys):
    p = _daily_csv(tmp_path / "d.csv")
    _argv(monkeypatch, "review_backtest", "--csv", str(p), "--reviewer", "off", "--rsi", "0")
    rb.main()
    assert "RSI 신호가 없습니다" in capsys.readouterr().out


def test_review_main_missing_csv(tmp_path, monkeypatch, capsys):
    _argv(monkeypatch, "review_backtest", "--csv", str(tmp_path / "none.csv"))
    with pytest.raises(SystemExit) as e:
        rb.main()
    assert e.value.code == 2 and "파일이 없습니다" in capsys.readouterr().err


def test_review_main_header_only_csv_exits(tmp_path, monkeypatch):
    p = tmp_path / "empty.csv"
    p.write_text("date,open,high,low,close,volume\n", encoding="utf-8")
    _argv(monkeypatch, "review_backtest", "--csv", str(p), "--reviewer", "off")
    with pytest.raises(SystemExit, match="데이터가 비어 있습니다"):
        rb.main()


# 2026-09-29 수정된 결함의 회귀 테스트
def test_review_main_zero_byte_csv_exits_with_message(tmp_path, monkeypatch):
    p = tmp_path / "zero.csv"
    p.write_text("", encoding="utf-8")
    _argv(monkeypatch, "review_backtest", "--csv", str(p), "--reviewer", "off")
    with pytest.raises(SystemExit, match="데이터가 비어 있습니다"):
        rb.main()


def test_summarize_empty_group_is_none():
    res = pd.DataFrame({"approved": [True, True], "fwd_5d_pct": [1.0, -1.0],
                        "fwd_10d_pct": [2.0, 1.0], "fwd_20d_pct": [0.0, 3.0]})
    s = rb.summarize(res).set_index("그룹")
    assert s.loc["승인", "건수"] == 2 and s.loc["승인", "5일 승률%"] == 50.0
    assert s.loc["거절", "건수"] == 0 and pd.isna(s.loc["거절", "5일 평균%"])


def test_synthetic_is_deterministic():
    a, b = rb.synthetic(100, seed=1), rb.synthetic(100, seed=1)
    pd.testing.assert_frame_equal(a, b)
    assert len(a) == 100 and (a["high"] >= a["close"]).all() and (a["low"] <= a["close"]).all()


def test_scalp_main_starts_from_bot_settings_defaults(tmp_path, monkeypatch, capsys):
    from strategy_builder.runtime import BotSettings

    p = _write_ticks(tmp_path / "t.jsonl", _tick_rows())
    seen = []
    orig = sb.run
    monkeypatch.setattr(sb, "run", lambda ticks, params, *a: seen.append(params) or orig(ticks, params, *a))
    _argv(monkeypatch, "scalp_backtest", "--ticks", str(p))
    sb.main()
    assert seen == [BotSettings().scalp_params()]  # 엔진 기본값(1칸·추격 끔)이 아니라 봇 기본 설정


def _maker_ticks(after: list[tuple[float, float, float]]) -> list:
    """워밍업 25초 평탄 → 돌파 틱(매수1 100,010 / 매도1 100,015) → after 의 (현재가, 매수1, 매도1)"""
    t0 = BASE.timestamp()
    flat = [(t0 + i, 100_000.0, 500, 100, 99_995.0, 100_000.0) for i in range(25)]
    brk = [(t0 + 25, 100_015.0, 500, 100, 100_010.0, 100_015.0)]
    rest = [(t0 + 26 + i, px, 500, 100, b, a) for i, (px, b, a) in enumerate(after)]
    return flat + brk + rest


def _maker_params():
    from strategy_builder.strategies.scalper import ScalpParams

    return ScalpParams(fast_sec=5, slow_sec=20, breakout_sec=20, trend_sec=0, min_imbalance=0, order_amount=1_000_000,
                       max_hold_sec=5, cooldown_sec=1000)


def test_run_maker_fills_at_bid_when_ask_comes_down():
    stats = {}
    eng = sb.run(_maker_ticks([(100_015.0, 100_010.0, 100_015.0), (100_010.0, 100_005.0, 100_010.0)]
                              + [(100_010.0, 100_005.0, 100_010.0)] * 10), _maker_params(), fill="maker", stats=stats)
    assert stats == {"maker_orders": 1, "maker_fills": 1}
    assert eng.trades[0].entry == 100_010.0  # 매도1(100,015)이 아니라 지정가(매수1)


def test_run_maker_cancels_after_wait_and_taker_unchanged():
    up = [(100_020.0 + 5 * i, 100_015.0 + 5 * i, 100_020.0 + 5 * i) for i in range(20)]
    stats = {}
    eng = sb.run(_maker_ticks(up), _maker_params(), fill="maker", maker_wait_sec=10, stats=stats)
    assert stats["maker_orders"] >= 1 and "maker_fills" not in stats  # 취소 뒤 다시 내도 계속 위로 달아남
    assert eng.trades == [] and eng.position is None and not eng.pending
    taker = sb.run(_maker_ticks(up), _maker_params())
    assert taker.trades[0].entry == 100_015.0  # 기본(시장가)은 예전처럼 매도1
    short = sb.run(_maker_ticks(up[:3]), _maker_params(), fill="maker")  # 데이터 끝까지 미체결 → 취소
    assert short.position is None and not short.pending


def test_scalp_main_maker_reports_fill_rate(tmp_path, monkeypatch, capsys):
    p = _write_ticks(tmp_path / "t.jsonl", _tick_rows())
    _argv(monkeypatch, "scalp_backtest", "--ticks", str(p), "--fill", "maker", *FAST)
    sb.main()
    assert "체결률" in capsys.readouterr().out


# =============================================================================
# fetch_bars
# =============================================================================

def test_fetch_bars_saves_skips_and_stops_after_empty_streak(tmp_path, fake_ka, monkeypatch, capsys):
    import scripts.fetch_bars as fb
    from datetime import date as _date

    from strategy_builder.core import data_fetcher

    days = list(fb.weekdays_back(_date(2026, 9, 1), _date(2026, 9, 30)))
    assert days[0] == _date(2026, 9, 30) and all(d.weekday() < 5 for d in days) and len(days) == 22
    (tmp_path / "069500-20260930.csv").write_text("t\n", encoding="utf-8")
    assert fb.existing_codes(tmp_path) == ["069500"] and fb.existing_codes(tmp_path / "none") == []
    bar = pd.DataFrame([["090000", 1, 1, 1, 1, 1, 1]], columns=data_fetcher.MINUTE_BAR_COLUMNS)
    answers = {"20260929": bar, "20260928": None}  # 그 밖은 빈 날 → 연속 10일이면 멈춤
    monkeypatch.setattr(data_fetcher, "get_minutes_on", lambda c, d, e: answers.get(d, bar.iloc[0:0]))
    fb.main(["--env", "demo", "--start", "2026-09-01", "--end", "2026-09-30", "--out", str(tmp_path)])
    out = capsys.readouterr().out
    assert "069500: 저장 1 · 있음 1 · 빈 날 10 · 실패 1" in out and "보관 기간 밖" in out
    assert (tmp_path / "069500-20260929.csv").exists() and os.environ["KIS_ENV"] == "demo"
    assert fake_ka.isPaperTrading()


def test_fetch_bars_errors(tmp_path, fake_ka, monkeypatch):
    import scripts.fetch_bars as fb

    with pytest.raises(SystemExit, match="종목이 없습니다"):
        fb.main(["--out", str(tmp_path)])
    with pytest.raises(SystemExit, match="날짜 형식"):
        fb.main(["--codes", "069500", "--start", "bad", "--out", str(tmp_path)])
    monkeypatch.setattr(fake_ka, "auth", lambda svr: False)
    with pytest.raises(SystemExit, match="인증 실패"):
        fb.main(["--codes", "069500", "--env", "real", "--out", str(tmp_path)])


# =============================================================================
# research_horizon
# =============================================================================

def _write_bars(folder: Path, code: str, days: int, start: str = "2026-01-05", drift: float = 0.001,
                gap: float = 0.0) -> None:
    """평일마다 09:00~15:29 1분봉 CSV - 종가가 하루 drift 만큼 오르고, 시가는 전일 종가 × (1+gap)"""
    import numpy as np

    folder.mkdir(exist_ok=True)
    d, px = datetime.fromisoformat(start), 10_000.0
    made = 0
    while made < days:
        if d.weekday() < 5:
            o = px * (1 + gap)
            ts = [f"{h:02d}{m:02d}00" for h in range(9, 16) for m in range(60) if (h, m) < (15, 30)]
            closes = np.linspace(o, o * (1 + drift), len(ts))
            pd.DataFrame({"t": ts, "open": closes, "high": closes, "low": closes, "close": closes,
                          "volume": 1, "acml_tr_pbmn": 1}).to_csv(folder / f"{code}-{d:%Y%m%d}.csv", index=False)
            px = closes[-1]
            made += 1
        d += timedelta(days=1)


def test_research_load_days_and_families(tmp_path):
    import scripts.research_horizon as rh

    _write_bars(tmp_path, "069500", 30, gap=0.006)
    _write_bars(tmp_path, "091160", 30, drift=-0.001)
    pd.DataFrame({"t": ["090000"], "open": [1], "high": [1], "low": [1], "close": [1]}).to_csv(
        tmp_path / "069500-20270101.csv", index=False)  # 봉 30개 미만 → 버림
    late = pd.DataFrame({"t": [f"1005{i:02d}" for i in range(40)], "open": 1, "high": 1, "low": 1, "close": 1})
    late.to_csv(tmp_path / "069500-20270102.csv", index=False)  # 첫 봉이 10:00 보다 늦음 → 버림
    days = rh.load_days(str(tmp_path))
    assert set(days["code"]) == {"069500", "091160"} and len(days) == 60
    assert rh.load_days(str(tmp_path), ["091160"])["code"].unique().tolist() == ["091160"]
    assert rh.load_days(str(tmp_path / "none")).empty
    up = days[days["code"] == "069500"]
    assert rh._tsmom(up, "5")["gross"].gt(0).all()  # 꾸준히 오름 → 모멘텀 매수 전부 이익
    assert rh._gap(up, "follow:0.5")["code"].eq("069500").all() and rh._gap(up, "revert:0.5").empty
    assert len(rh._overnight(days, "all")) == 58 and rh._overnight(days, "down")["code"].eq("091160").all()
    assert rh._overnight(days, "up")["code"].eq("069500").all()
    assert len(rh._last30(days, "0")) > 0 and rh._rel_strength(days, "5")["code"].eq("069500").all()
    net = rh.daily_net(rh._tsmom(up, "5"), {"069500": 0.01})
    assert net.index.is_monotonic_increasing and rh.daily_net(pd.DataFrame(columns=["date", "code", "gross"]), {}).empty
    assert rh.t_stat(pd.Series([1.0])) == 0.0 and rh.t_stat(pd.Series([1.0, 1.0])) == 0.0
    assert rh.t_stat(pd.Series([1.0, 2.0, 3.0])) > 0


def test_research_pairs_only_adjacent_trading_days(tmp_path):
    """늦게 연 날은 남기고, 한 종목 파일이 빠진 날은 전후를 이어 붙이지 않는다 (오버나이트가 이틀을 건너뛰지 않게)"""
    import scripts.research_horizon as rh

    _write_bars(tmp_path, "069500", 10)
    _write_bars(tmp_path, "091160", 10)
    df = pd.read_csv(tmp_path / "069500-20260107.csv", dtype={"t": str})
    df[df["t"] >= "100000"].to_csv(tmp_path / "069500-20260107.csv", index=False)  # 10:00 개장한 날
    (tmp_path / "069500-20260112.csv").unlink()  # 이날 069500 파일만 빠짐
    days = rh.load_days(str(tmp_path))
    late = days[(days["code"] == "069500") & (days["date"] == pd.Timestamp("2026-01-07"))]
    assert len(late) == 1 and math.isnan(late["p0930"].iloc[0])
    on = rh._overnight(days, "all")
    a = on[on["code"] == "069500"]
    assert len(a) == 7 and pd.Timestamp("2026-01-13") not in set(a["date"])  # 01-09 → 01-13 짝 없음
    assert len(on[on["code"] == "091160"]) == 9
    prev = rh._with_prev(days)
    row = prev[(prev["code"] == "069500") & (prev["date"] == pd.Timestamp("2026-01-13"))]
    assert math.isnan(row["prev_close"].iloc[0])


def test_research_spreads_skip_broken_lines_and_mdd_counts_first_day(tmp_path):
    import scripts.research_allocation as ra
    import scripts.research_horizon as rh

    (tmp_path / "ticks-2026-09-29.jsonl").write_text(
        json.dumps({"code": "069500", "bid1": 100, "ask1": 101}) + "\n"
        + json.dumps({"code": "069500", "bid1": 0, "ask1": 101}) + "\n" + '{"code": "0695', encoding="utf-8")
    assert rh.spreads_from_ticks(str(tmp_path)) == {"069500": pytest.approx(0.995, abs=1e-3)}
    (tmp_path / "ticks-2026-09-29.jsonl").write_text('{"code": "0695', encoding="utf-8")
    assert rh.spreads_from_ticks(str(tmp_path)) == {}
    assert ra.metrics(pd.Series([-0.1, 0.05]))["mdd"] == -10.0  # 첫날 손실도 낙폭


def test_research_walk_forward_and_main(tmp_path, monkeypatch, capsys):
    import scripts.research_horizon as rh

    _write_bars(tmp_path, "069500", 130, gap=0.004)  # 약 6개월
    days = rh.load_days(str(tmp_path))
    fam = rh.FAMILIES[0]
    r = rh.walk_forward(days, fam, {}, 2)
    assert r["picks"] and set(r["picks"].values()) <= set(fam.params) and len(r["oos"]) > 0
    table = rh.evaluate(days, {}, 2)
    assert list(table["후보"]) == [f.name for f in rh.FAMILIES] and table.iloc[0]["통과"]  # 매일 오르면 모멘텀 통과
    assert rh.walk_forward(days.iloc[0:0], fam, {}, 2)["oos"].empty
    ticks = tmp_path / "ticks"
    ticks.mkdir()
    assert rh.spreads_from_ticks(str(ticks)) == {}
    (ticks / "ticks-2026-10-01.jsonl").write_text(
        json.dumps({"ts": "2026-10-01T10:00:00", "code": "069500", "price": 100, "bid1": 99.5, "ask1": 100.5}) + "\n",
        encoding="utf-8")
    assert rh.spreads_from_ticks(str(ticks)) == {"069500": 1.0}
    rh.main(["--bars", str(tmp_path), "--train-months", "2", "--ticks-dir", str(ticks)])
    out = capsys.readouterr().out
    assert "1종목" in out and "틱 실측" in out and "시계열 모멘텀" in out
    with pytest.raises(SystemExit, match="분봉이 없습니다"):
        rh.main(["--bars", str(tmp_path / "none")])


def test_branch_edges_maker_without_stats_fetch_full_range_research_empty_param(tmp_path, fake_ka, monkeypatch, capsys):
    import scripts.fetch_bars as fb
    import scripts.research_horizon as rh
    from strategy_builder.core import data_fetcher

    eng = sb.run(_maker_ticks([(100_010.0, 100_005.0, 100_010.0)] * 10), _maker_params(), fill="maker")
    assert eng.trades and eng.trades[0].entry == 100_010.0  # stats 없이도 체결
    bar = pd.DataFrame([["090000", 1, 1, 1, 1, 1, 1]], columns=data_fetcher.MINUTE_BAR_COLUMNS)
    monkeypatch.setattr(data_fetcher, "get_minutes_on", lambda c, d, e: bar)
    fb.main(["--codes", "069500", "--start", "2026-09-28", "--end", "2026-09-30", "--out", str(tmp_path / "b")])
    assert "저장 3" in capsys.readouterr().out
    _write_bars(tmp_path / "r", "069500", 70, drift=-0.002)  # 매일 내림 → 모멘텀 거래 없음
    days = rh.load_days(str(tmp_path / "r"))
    assert rh.walk_forward(days, rh.FAMILIES[0], {}, 1)["oos"].empty


# =============================================================================
# research_allocation / fetch_daily
# =============================================================================

def _write_daily(folder: Path, years: int = 5, skip: tuple = ()) -> None:
    """UNIVERSE 종목별 평일 일봉 CSV - 주식은 오르내림, 채권·현금은 완만히 오름 (재현 가능한 난수)"""
    import numpy as np

    import scripts.research_allocation as ra

    folder.mkdir(exist_ok=True)
    dates = pd.bdate_range("2015-01-01", periods=years * 245)
    rng = np.random.default_rng(0)
    for i, c in enumerate(ra.UNIVERSE):
        if c in skip:
            continue
        mu, sd = (0.0006, 0.012) if c in ra.EQUITIES else (0.0002, 0.003)
        cycle = np.sin(np.arange(len(dates)) / 120 + i) * 0.002 if c in ra.EQUITIES else 0.0
        px = 100 * np.cumprod(1 + mu + cycle + rng.normal(0, sd, len(dates)))
        pd.DataFrame({"date": dates.strftime("%Y%m%d"), "open": px, "high": px, "low": px, "close": px,
                      "volume": 1}).to_csv(folder / f"{c}.csv", index=False)


def test_allocation_strategies_simulate_and_metrics(tmp_path):
    import scripts.research_allocation as ra

    _write_daily(tmp_path)
    px = ra.load_prices(str(tmp_path))
    ind = ra.Ind(px, px.pct_change())
    for fam in ra.FAMILIES:
        w = fam.fn(ind, fam.params[0])
        assert list(w.columns) == list(px.columns)
        assert ((w.sum(axis=1) - 1).abs() < 1e-9).all() and (w >= -1e-12).all().all()
    w = ra.s_trend_vt(ind, "120:100:8")
    assert w[ra.CASH].iloc[0] == 1.0  # 지표 준비 전에는 현금
    r, turn = ra.simulate(ra.s_hold(ind, "069500"), ind.ret, 5, 0.05)
    assert turn < 1 and r.iloc[0] == 0.0  # 첫날은 현금, 결정은 하루 늦게
    r2, _ = ra.simulate(ra.s_hold(ind, "069500"), ind.ret, 5, 1.0)
    assert r2.iloc[1] < r.iloc[1]  # 비용이 크면 진입일 수익이 그만큼 작다
    _, turn_wide = ra.simulate(ra.s_static(ind, "60:40:0"), ind.ret, 50, 0.05)
    _, turn_tight = ra.simulate(ra.s_static(ind, "60:40:0"), ind.ret, 0.5, 0.05)
    assert turn_tight > turn_wide  # 재조정 폭이 좁으면 더 자주 맞춘다
    assert ra.metrics(pd.Series(dtype=float))["cagr"] == 0.0
    m = ra.metrics(pd.Series([0.01, -0.02, 0.01]))
    assert m["mdd"] < 0 and m["vol"] > 0
    assert ra.metrics(pd.Series([0.0, 0.0]))["sharpe"] == 0.0
    idx = pd.bdate_range("2020-01-01", periods=4)
    end = idx[-1] + pd.Timedelta(days=1)
    res = {"a": pd.Series([0.1, -0.5, 0.1, 0.1], index=idx), "b": pd.Series([-0.1, -0.3, 0.0, 0.0], index=idx)}
    assert ra.pick(res, idx[0], end, 15.0) == "b"  # 둘 다 한도 밖 → 낙폭 작은 쪽
    res["c"] = pd.Series([0.01] * 4, index=idx)
    assert ra.pick(res, idx[0], end, 15.0) == "c"


def test_allocation_walk_forward_evaluate_and_main(tmp_path, monkeypatch, capsys):
    import scripts.research_allocation as ra

    _write_daily(tmp_path)
    monkeypatch.setattr(ra, "FAMILIES", [ra.Family("보유", ra.s_hold, ["069500"], True),
                                         ra.Family("고정", ra.s_static, ["60:40:0", "30:50:20"])])
    px = ra.load_prices(str(tmp_path))
    table, picks = ra.evaluate(px, 15.0, 5.0, 0.05)
    start = px.index[260]
    assert list(table["전략"]) == ["보유", "고정"] and set(picks["고정"]) == {2019}
    assert all(pd.Timestamp(year=y, month=1, day=1) >= start + pd.DateOffset(years=3) for y in picks["고정"])
    one = {"x": pd.Series([0.0], index=[pd.Timestamp("2015-06-01")])}
    oos, p, turn = ra.walk_forward(one, {}, px.pct_change(), pd.Timestamp("2015-01-01"), 15, 5, 0.05)
    assert oos.empty and p == {} and turn == 0.0
    ra.main(["--daily", str(tmp_path)])
    out = capsys.readouterr().out
    assert "낙폭 한도 -15.0%" in out and "고정" in out
    monkeypatch.setattr(ra, "pick", lambda res, lo, hi, dd: sorted(res)[hi.year % len(res)])
    _write_daily(tmp_path / "long", years=7)
    ra.main(["--daily", str(tmp_path / "long")])
    assert "연도별 선택 파라미터" in capsys.readouterr().out
    _write_daily(tmp_path / "partial", skip=(ra.GOLD,))
    with pytest.raises(SystemExit, match="일봉 파일이 없습니다"):
        ra.load_prices(str(tmp_path / "partial"))


def test_allocation_walk_forward_charges_cost_when_pick_switches(tmp_path, monkeypatch):
    """연도마다 설정이 바뀌면 이어 받은 포지션을 다시 맞추는 매매가 생기고 비용이 든다 (이어 붙인 목표를 한 번에 시뮬레이션)"""
    import scripts.research_allocation as ra

    _write_daily(tmp_path, years=8)
    px = ra.load_prices(str(tmp_path))
    ind = ra.Ind(px, px.pct_change())
    start = px.index[260]
    targets = {p: ra.s_hold(ind, p) for p in ("069500", "143850")}
    results = {p: ra.simulate(t, ind.ret, 5, 0.05)[0].loc[start:] for p, t in targets.items()}
    monkeypatch.setattr(ra, "pick", lambda res, lo, hi, dd: "069500")
    fixed, picks, turn_fixed = ra.walk_forward(results, targets, ind.ret, start, 15, 5, 0.05)
    assert len(picks) >= 2 and turn_fixed < 0.5  # 처음 한 번 사고 끝
    assert fixed.index[0] == px.index[px.index.year == min(picks)][0]
    monkeypatch.setattr(ra, "pick", lambda res, lo, hi, dd: ("069500", "143850")[hi.year % 2])
    switching, _, turn_switch = ra.walk_forward(results, targets, ind.ret, start, 15, 5, 0.05)
    assert turn_switch > turn_fixed * 2  # 해마다 전량 교체
    no_cost, _, _ = ra.walk_forward(results, targets, ind.ret, start, 15, 5, 0.0)
    assert (1 + switching).prod() < (1 + no_cost).prod()  # 교체 매매 비용이 검증 수익에 들어간다


def test_allocation_load_prices_warns_about_dropped_gap(tmp_path, capsys):
    import scripts.research_allocation as ra

    _write_daily(tmp_path)
    d = pd.read_csv(tmp_path / f"{ra.GOLD}.csv", dtype={"date": str})
    d.drop(index=range(400, 410)).to_csv(tmp_path / f"{ra.GOLD}.csv", index=False)  # 10일 빈 구간
    px = ra.load_prices(str(tmp_path))
    err = capsys.readouterr().err
    assert "경고: 공통 시작일 뒤" in err and ra.GOLD in err and len(px) < 5 * 245


def test_fetch_daily_saves_and_merges_names(tmp_path, fake_ka, monkeypatch, capsys):
    import scripts.fetch_daily as fd
    from strategy_builder.core import data_fetcher

    df = pd.DataFrame([["20260105", 1, 1, 1, 1, 1]], columns=data_fetcher.DAILY_COLUMNS)
    answers = {"069500": ("KODEX 200", df), "148070": None, "999999": ("", df.iloc[0:0])}
    monkeypatch.setattr(data_fetcher, "get_daily_range", lambda c, s, e, env: answers[c])
    (tmp_path / "names.csv").write_text("code,name,first,last,rows\n069500,old,1,1,1\n114260,KODEX 3y,1,1,1\n",
                                        encoding="utf-8")
    old = pd.DataFrame([["20020102", 5, 5, 5, 5, 5], ["20260105", 9, 9, 9, 9, 9]], columns=data_fetcher.DAILY_COLUMNS)
    old.to_csv(tmp_path / "069500.csv", index=False)  # 예전에 받은 긴 기록
    fd.main(["--codes", "069500", "148070", "999999", "--out", str(tmp_path)])
    out = capsys.readouterr().out
    assert "069500 KODEX 200: 받음 20260105" in out and "148070: 실패" in out
    assert "999999: 데이터 없음 (이름 없음)" in out
    saved = pd.read_csv(tmp_path / "069500.csv", dtype={"date": str})
    # 겹친 날은 새 값, 종가가 달라(9 → 1) 수정주가 기준이 바뀐 것으로 보고 예전 행도 새 기준으로 (5 × 1/9)
    assert saved["date"].tolist() == ["20020102", "20260105"] and saved["close"].tolist() == [pytest.approx(5 / 9), 1]
    names = pd.read_csv(tmp_path / "names.csv", dtype=str)
    assert names["code"].tolist() == ["069500", "114260"] and names["name"].iloc[0] == "KODEX 200"
    assert names["first"].iloc[0] == "20020102" and names["rows"].iloc[0] == "2"
    fd.main(["--codes", "148070", "--out", str(tmp_path / "new")])  # 저장할 것 없음 → names.csv 안 만듦
    assert not (tmp_path / "new" / "names.csv").exists()
    fd.main(["--codes", "069500", "--out", str(tmp_path / "fresh")])  # 기존 파일 없음 → 받은 그대로
    assert pd.read_csv(tmp_path / "fresh" / "069500.csv", dtype={"date": str})["date"].tolist() == ["20260105"]
    with pytest.raises(SystemExit, match="날짜 형식"):
        fd.main(["--start", "bad", "--out", str(tmp_path)])
    monkeypatch.setattr(fake_ka, "auth", lambda svr: False)
    with pytest.raises(SystemExit, match="인증 실패"):
        fd.main(["--env", "real", "--out", str(tmp_path)])
