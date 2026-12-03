"""
코드 리뷰(2026-10-11)에서 찾은 결함의 재현 테스트.

- 엔진: 장중 시작 때 받은 시가가 첫 틱·seed 에서 지워지던 문제, 운영 중 더 긴 창으로 바꾼 직후 잘린 틱 창으로 진입하던 문제
- 섀도: 변형별 시장 기준 국면, 장중에 새로 생긴 변형의 시가·지표 채우기
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from strategy_builder.strategies import ScalpEngine, ShadowBook
from strategy_builder.strategies.market_stance import MarketStance
from tests.test_scalper import FLAT, T0, P, feed

DAY = "20260929"  # T0 의 날짜
PM13 = datetime(2026, 9, 29, 13, 0, 0).timestamp()


# ---------------------------------------------------------------------------
# 1. 장중 시작: 시가 유지
# ---------------------------------------------------------------------------


def test_day_open_given_before_warm_up_survives_seed_and_first_tick():
    """워밍업 순서(set_day_open → seed → 첫 틱)에서 시가가 첫 분봉·첫 틱으로 바뀌지 않는다"""
    eng = ScalpEngine(replace(P, regime_day_pct=1.0, regime_hour_pct=0.0))
    eng.set_day_open(10_000)
    assert eng._day_open == 10_000  # 틱 전에도 보인다
    eng2 = ScalpEngine(eng.params)
    eng2.set_day_open(10_000, DAY)
    n = eng2.seed([(PM13 - 3600 + 60 * i, 9_850) for i in range(60)], DAY)
    assert n == 60 and eng2._day_open == 10_000
    eng2.on_tick(PM13, 9_850)
    assert eng2._day_open == 10_000 and eng2.regime == "일간 하락 (시가 대비 -1.50%)"


def test_day_open_for_another_day_is_not_used():
    """다른 날짜의 시가는 쓰지 않고 그날 첫 정규장 가격을 시가로 본다"""
    eng = ScalpEngine(replace(P, regime_day_pct=1.0))
    eng.set_day_open(10_000, "20260928")
    eng.on_tick(PM13, 9_850)
    assert eng._day_open == 9_850 and eng.regime is None
    eng.set_day_open(10_000, "20260930")  # 다른 날 시가는 지금 보는 날에 쓰지 않는다
    assert eng._day_open == 9_850
    eng.set_day_open(10_000, DAY)  # 같은 날이면 틱을 받은 뒤에도 바로 반영
    eng.on_tick(PM13 + 1, 9_850)
    assert eng.regime == "일간 하락 (시가 대비 -1.50%)"


def test_seed_with_explicit_day_for_replay():
    """재생은 과거 날짜를 day 로 넘겨 채운다 (기본은 오늘만)"""
    pts = [(PM13 - 60 * i, 10_000) for i in range(1, 5)]
    assert ScalpEngine(P).seed(pts) == 0  # 오늘이 아니라 버림
    assert ScalpEngine(P).seed(pts, DAY) == 4


# ---------------------------------------------------------------------------
# 3. 운영 중 창 길이 변경
# ---------------------------------------------------------------------------


def test_longer_breakout_window_after_live_switch_waits_for_full_history():
    """20초 창으로 돌다 120초로 바꾸면, 버린 기록이 창 안에 있는 동안은 잘린 고가로 돌파 매수하지 않는다"""
    eng = ScalpEngine(replace(P, breakout_sec=20, min_imbalance=5))  # 잔량비로 진입만 막아 둔다
    assert feed(eng, [100_000] * 25 + [100_200] + [100_000] * 100, bid_volume=1, ask_volume=100) == []
    eng.params = replace(P, breakout_sec=120)  # 100,200 은 20초 보관이라 이미 버려짐
    assert feed(eng, [100_010], start=T0 + 126) == []
    assert eng.last_block == "틱 부족"
    later = feed(eng, [100_000] * 125 + [100_010], start=T0 + 127)  # 120초가 다시 차면 정상 판단
    assert [d.action for _, d in later] == ["BUY"]


def test_window_complete_when_nothing_dropped():
    """기록을 버린 적이 없으면 창이 길어도 그대로 판단한다 (장 시작 직후 동작 유지)"""
    eng = ScalpEngine(replace(P, breakout_sec=120))
    out = feed(eng, FLAT + [100_100])
    assert [d.action for _, d in out] == ["BUY"]


# ---------------------------------------------------------------------------
# 7. 섀도: 변형별 시장 국면, 새 변형 준비
# ---------------------------------------------------------------------------


def test_shadow_market_regime_per_variant():
    """dict 로 주면 변형마다 그 값(없는 변형은 None), 문자열이면 모두 같은 값"""
    book = ShadowBook({"a": P, "b": P})
    book.on_tick(T0, 100_000, market_regime={"a": "일간 하락 (시가 대비 -1.20%)"})
    assert book.engines["a"].market_regime == "일간 하락 (시가 대비 -1.20%)"
    assert book.engines["b"].market_regime is None
    book.on_tick(T0 + 1, 100_000, market_regime="x")
    assert {e.market_regime for e in book.engines.values()} == {"x"}


def test_shadow_new_variant_gets_day_open_and_price_history():
    """장중에 새로 생긴 변형은 받아 둔 시가와 기존 엔진의 분별 가격으로 채워 시작한다"""
    book = ShadowBook({"a": P})
    book.set_day_open(101_000, DAY)
    for i in range(300):
        book.on_tick(T0 + i, 100_000 + i)
    book.set_params({"a": P, "b": replace(P, regime_day_pct=0.5)})
    b = book.engines["b"]
    assert b._day_open == 101_000 and len(b._minute_px) == 5 and b._first_ts is not None
    book.on_tick(T0 + 300, 100_300)
    assert b.regime == "일간 하락 (시가 대비 -0.69%)"
    assert ShadowBook({"a": P}).engines["a"].minute_prices() == ([], None)
    cold = ShadowBook({"a": P})
    cold.set_day_open(0)  # 0·None 은 무시 (새 변형에도 넣지 않음)
    cold.set_params({"a": P, "b": P})  # 받은 시가도, 틱도 없으면 빈 엔진으로 시작
    assert cold.engines["b"]._day_open is None and cold.engines["b"]._first_ts is None


def test_shadow_prev_close_and_market_stance_reach_every_variant():
    """전일 종가는 모든 가상 엔진에(나중에 생기는 변형에도), 시장 스탠스는 틱마다 모든 변형에 같은 값으로 넣는다
    (등급은 가격만으로 정해져 변형마다 다르지 않다 - 켬/끔 변형이 같은 값을 받아 적용 여부만 다르게)."""
    book = ShadowBook({"a": P})
    book.set_prev_close(100_000, DAY)
    book.set_prev_close(0, DAY)  # 0·None 은 무시 (받아 둔 값을 지우지 않음)
    book.set_params({"a": P, "b": replace(P, stance=True)})
    assert {e._prev_close for e in book.engines.values()} == {100_000}
    crash = MarketStance(0, -3.0)
    book.on_tick(T0, 97_000, market_stance=crash)
    assert all(e.market_stance is crash for e in book.engines.values())
    assert book.engines["b"].stance == MarketStance(0, -3.0)  # 자기 값도 전일 종가로 계산
    book.on_tick(T0 + 1, 97_000)  # 주지 않으면 None (중립)
    assert all(e.market_stance is None for e in book.engines.values())


# ---------------------------------------------------------------------------
# 6·14·지정가 추가매수. 재생 백테스트
# ---------------------------------------------------------------------------

import sys  # noqa: E402
from pathlib import Path  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import scalp_backtest as sb  # noqa: E402

from tests.test_pyramiding import PT, RISE, WARM  # noqa: E402


def _bars_csv(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("t,open,high,low,close\n090000,10000,10010,9990,10000\n"
                    "125900,9900,9900,9850,9850\n130000,9850,9850,9850,9850\n", encoding="utf-8")
    return path


def test_replay_finds_bars_and_anchors_day_open(tmp_path):
    """틱 폴더/bars → 틱 폴더/../real/bars 순서로 그날 분봉을 찾고, 09:00 봉 시가와 첫 틱 이전 봉만 쓴다"""
    ticks = tmp_path / "demo" / "ticks-2026-09-29.jsonl"
    ticks.parent.mkdir()
    assert sb.find_bars(str(ticks), "069500", PM13) is None and sb.find_bars(str(ticks), None, PM13) is None
    real = _bars_csv(tmp_path / "real" / "bars" / "069500-20260929.csv")
    assert sb.find_bars(str(ticks), "069500", PM13) == real
    own = _bars_csv(tmp_path / "demo" / "bars" / "069500-20260929.csv")
    assert sb.find_bars(str(ticks), "069500", PM13) == own
    assert sb.find_bars(str(ticks), "069500", PM13, str(tmp_path / "real" / "bars")) == real
    day_open, pts = sb.load_anchor(real, PM13)
    assert day_open == 10_000 and [px for _, px in pts] == [10_000, 9_850]  # 13:00 봉은 첫 틱 이후라 제외
    eng = sb.run([(PM13 + i, 9_850, None, None, None, None) for i in range(5)],
                 replace(P, regime_day_pct=1.0), day_open=day_open, warmup=pts)
    assert eng._day_open == 10_000 and eng.regime == "일간 하락 (시가 대비 -1.50%)"
    assert sb.run([(PM13, 9_850, None, None, None, None)], replace(P, regime_day_pct=1.0)).regime is None


def test_replay_cli_prints_anchor_and_can_turn_it_off(tmp_path, monkeypatch, capsys):
    import json
    ticks = tmp_path / "real" / "ticks-2026-09-29.jsonl"
    ticks.parent.mkdir()
    ticks.write_text("".join(json.dumps({"ts": datetime.fromtimestamp(PM13 + i).isoformat(), "code": "069500",
                                         "price": 9_850}) + "\n" for i in range(3)), encoding="utf-8")
    _bars_csv(tmp_path / "real" / "bars" / "069500-20260929.csv")
    monkeypatch.setattr(sys, "argv", ["scalp_backtest", "--ticks", str(ticks), "--code", "069500"])
    sb.main()
    assert "시가·워밍업: 069500-20260929.csv (시가 10,000, 첫 틱 이전 분봉 2개)" in capsys.readouterr().out
    (tmp_path / "real" / "bars" / "069500-20260929.csv").write_text("t,open,high,low,close\n100000,1,1,1,1\n",
                                                                    encoding="utf-8")
    sb.main()
    assert "(09:00 봉 없음, 첫 틱 이전 분봉 1개)" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["scalp_backtest", "--ticks", str(ticks), "--code", "069500", "--no-anchor"])
    sb.main()
    assert "시가·워밍업" not in capsys.readouterr().out


def test_replay_maker_fill_only_for_new_entries():
    """지정가 가정은 신규 매수만 - 추가매수는 시장가로 바로 체결해 대기 중 청산이 멈추지 않게 한다"""
    ticks = [(T0 + i, px, None, None, px, px - 100) for i, px in enumerate(WARM + RISE)]  # 다음 틱 매도1 ≤ 지정가 → 체결
    stats = {}
    eng = sb.run(ticks, PT, fill="maker", stats=stats)
    assert stats["maker_orders"] == len(eng.trades) and max(t.qty for t in eng.trades) > 9  # 추가매수는 했다


# ---------------------------------------------------------------------------
# 2·4·8. 대시보드가 읽는 봇 상태
# ---------------------------------------------------------------------------

import main  # noqa: E402
from strategy_builder.core import data_fetcher  # noqa: E402
from strategy_builder.runtime import BOT_STATE, BotSettings, SettingsError  # noqa: E402
from tests.test_main import DummyExecutor  # noqa: E402
from tests.test_main_full import _holdings  # noqa: E402


def test_session_strategy_in_snapshot():
    """세션이 실제로 쓰는 전략을 남긴다 (설정의 전략은 저장 즉시 바뀌지만 재시작해야 적용)"""
    BOT_STATE.reset()
    BOT_STATE.set_session("demo", "local", {"069500": "K"}, "scalp")
    assert BOT_STATE.snapshot()["strategy"] == "scalp"
    BOT_STATE.set_session("demo", "local", {"069500": "K"})
    assert BOT_STATE.snapshot()["strategy"] is None


def test_kill_switch_clears_position_rows_of_sold_watch_stocks(monkeypatch):
    """킬 스위치로 판 관심종목 행은 포지션을 지운다 (관심종목이 아닌 보유 종목은 행을 만들지 않음)"""
    BOT_STATE.reset()
    BOT_STATE.set_session("demo", "local", {"069500": "K"}, "scalp")
    BOT_STATE.update_stock("069500", position={"qty": 8})
    monkeypatch.setattr(main, "_active_clients", {"069500": object()})
    monkeypatch.setattr(data_fetcher, "get_holdings_checked",
                        lambda env: _holdings(("069500", "K", 8), ("005930", "삼성전자", 1)))
    main.KillSwitch(DummyExecutor())._liquidate_all_and_signal_shutdown(-0.05, 1_000_000, 950_000)
    rows = {r["code"]: r for r in BOT_STATE.snapshot()["stocks"]}
    assert rows["069500"]["position"] is None and rows["069500"]["waiting"] == "킬 스위치 전량 매도"
    assert "005930" not in rows
    main.KILL_SWITCH_EVENT.clear()


def test_settings_error_carries_field():
    try:
        BotSettings.from_dict({"watchlist": {"069500": "K"}, "scalp_fast_sec": 100, "scalp_slow_sec": 60})
    except SettingsError as e:
        assert e.field == "scalp_fast_sec"
    else:  # pragma: no cover
        raise AssertionError("검증 실패가 나야 함")
    assert SettingsError("x").field is None


# ---------------------------------------------------------------------------
# 가능성 항목: 자산 추이 시각, 수정주가 기준 병합
# ---------------------------------------------------------------------------


def test_equity_timestamps_stay_increasing_when_clock_goes_back(monkeypatch):
    import strategy_builder.runtime.state as st

    BOT_STATE.reset()
    clock = iter([1000.0, 999.0, 999.0, 1001.0])
    monkeypatch.setattr(st.time, "time", lambda: next(clock))
    for v in (1, 2, 3, 4):
        BOT_STATE.record_equity(v)
    ts = [p[0] for p in BOT_STATE.snapshot()["equity"]]
    assert ts == [1_000_000, 1_000_001, 1_000_002, 1_001_000]
    assert [p[1] for p in BOT_STATE.snapshot(equity_after=1_000_000)["equity"]] == [2, 3, 4]


def test_merge_daily_rescales_old_rows_when_adjusted_basis_changes(tmp_path, capsys):
    import pandas as pd

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import scripts.fetch_daily as fd

    path = tmp_path / "069500.csv"
    pd.DataFrame({"date": ["20200101", "20200102"], "open": [200.0, 200.0], "high": [200.0, 200.0],
                  "low": [200.0, 200.0], "close": [200.0, 200.0], "volume": [10, 10]}).to_csv(path, index=False)
    new = pd.DataFrame({"date": ["20200102", "20200103"], "open": [100.0, 101.0], "high": [100.0, 101.0],
                        "low": [100.0, 101.0], "close": [100.0, 101.0], "volume": [20, 20]})
    out = fd.merge_daily(path, new)  # 2:1 분할 뒤 다시 받음
    assert out["close"].tolist() == [100.0, 100.0, 101.0] and out["volume"].tolist() == [20, 20, 20]
    assert "수정주가 기준 변경 감지" in capsys.readouterr().out
    same = pd.DataFrame({"date": ["20200102"], "open": [200.0], "high": [200.0], "low": [200.0], "close": [200.0],
                         "volume": [10]})
    assert fd.merge_daily(path, same)["close"].tolist() == [200.0, 200.0]  # 기준이 같으면 그대로
    later = pd.DataFrame({"date": ["20200105"], "open": [50.0], "high": [50.0], "low": [50.0], "close": [50.0],
                          "volume": [1]})
    assert fd.merge_daily(path, later)["close"].tolist() == [200.0, 200.0, 50.0]  # 겹치는 날 없으면 비교하지 않음
