"""오버나잇 순수 로직·상태 파일 (runtime/overnight.py 1부) - KIS 호출 없음."""

from __future__ import annotations

import pytest

from strategy_builder.runtime import overnight as on
from strategy_builder.runtime.profile import PROJECT_ROOT, current


def test_buy_targets_floor_within_budget():
    assert on.buy_targets(["A"], {"A": 95_005}, {}, cash=997_230, budget=1_000_000) == {"A": 10}


def test_buy_targets_counts_unsold_holdings():
    assert on.buy_targets(["A"], {"A": 95_005}, {"A": 190_010}, cash=807_220, budget=1_000_000) == {"A": 8}
    assert on.buy_targets(["A"], {"A": 95_005}, {"A": 1_200_000}, cash=0, budget=1_000_000) == {"A": 0}  # 넘치면 안 삼


def test_buy_targets_budget_caps_cash_and_splits_evenly():
    assert on.buy_targets(["A", "B"], {"A": 50_000, "B": 25_000}, {}, cash=2_000_000, budget=500_000) == {"A": 5, "B": 10}
    assert on.buy_targets(["A", "B"], {"A": 50_000}, {}, cash=1_000_000, budget=1_000_000) == {"A": 10, "B": 0}
    assert on.buy_targets([], {}, {}, cash=1_000_000, budget=1_000_000) == {}


def test_night_pnl_commission_both_sides_and_tax():
    assert on.night_pnl(950_050, 960_000, 0.015, False) == pytest.approx(9_950 - 1_910_050 * 0.00015)
    assert on.night_pnl(950_050, 960_000, 0.015, True) == pytest.approx(9_950 - 1_910_050 * 0.00015 - 0.154 * 9_950)
    assert on.night_pnl(960_000, 950_050, 0.015, True) == pytest.approx(-9_950 - 1_910_050 * 0.00015)  # 손실엔 세금 없음


def test_constants_match_spec():
    assert (on.BUY_TIME, on.SELL_DEADLINE, on.SELL_RETRY_SEC, on.ACCOUNT_RETRY_SEC) == ("15:12", "09:30", 300, 60)
    assert (on.NIGHT_LOSS_ALERT_PCT, on.TAX_RATE) == (2.0, 0.154)
    assert on.TAXED_CODES == frozenset({"143850", "133690", "360750"})
    assert on.OVERNIGHT_NAMES["102110"] == "TIGER 200"
    lim = on.OvernightLimits()
    assert (lim.codes, lim.budget, lim.max_order_amount, lim.max_drawdown_pct, lim.dry_run, lim.commission_pct) == \
        ((), 1_000_000, 0, 15.0, True, 0.015)


def test_default_state_path(monkeypatch):
    monkeypatch.setenv("OVERNIGHT_STATE_PATH", "x/y.json")
    assert on.default_state_path() == PROJECT_ROOT / "x" / "y.json"
    monkeypatch.delenv("OVERNIGHT_STATE_PATH")
    assert on.default_state_path() == PROJECT_ROOT / "config" / f"overnight_state.{current()}.json"


def test_state_uses_isolated_path_in_tests(tmp_path):
    assert on.OvernightState().path == tmp_path / "logs" / "overnight_state.json"  # conftest 가 임시 경로로


def test_state_missing_file_is_empty(tmp_path):
    s = on.OvernightState(tmp_path / "s.json").load()
    assert (s.qty, s.cost, s.cum_pnl, s.peak_pnl, s.halted, s.last_buy_day, s.broken) == ({}, {}, 0.0, 0.0, False,
                                                                                         None, False)
    assert s.codes() == []


@pytest.mark.parametrize("content", ["{oops", "[1, 2]", '{"qty": {"A": "x"}}', '{"cum_pnl": "1"}'])
def test_state_broken_file_sets_flag_and_is_never_overwritten(tmp_path, content):
    p = tmp_path / "s.json"
    p.write_text(content, encoding="utf-8")
    s = on.OvernightState(p).load()
    assert s.broken is True
    s.record_buy("A", 1, 100_000)
    s.mark_bought("2026-10-30")
    assert p.read_text(encoding="utf-8") == content
    assert s.to_dict()["broken"] is True


def test_state_round_trip(tmp_path):
    p = tmp_path / "s.json"
    s = on.OvernightState(p).load()
    s.record_buy("A", 10, 950_050)
    s.mark_bought("2026-10-30")
    s.halt("낙폭", "2026-10-30T15:12:00")
    again = on.OvernightState(p).load()
    assert again.to_dict() == s.to_dict()
    assert again.qty == {"A": 10} and again.last_buy_day == "2026-10-30" and again.halted
    assert not list(tmp_path.glob("*.tmp"))


def test_record_sell_uses_average_cost_and_updates_peak(tmp_path):
    s = on.OvernightState(tmp_path / "s.json").load()
    s.record_buy("A", 10, 950_050)
    pnl = s.record_sell("A", 4, 384_000, commission_pct=0.015, taxed=False)
    assert pnl == pytest.approx(on.night_pnl(380_020, 384_000, 0.015, False))
    assert s.qty == {"A": 6}
    assert s.cost["A"] == pytest.approx(570_030)
    assert s.cum_pnl == pytest.approx(pnl) and s.peak_pnl == pytest.approx(pnl)
    s.record_sell("A", 6, 570_030, commission_pct=0.0, taxed=False)
    assert s.codes() == [] and "A" not in s.cost


def test_record_sell_unrecorded_shares_use_fallback_avg(tmp_path):
    s = on.OvernightState(tmp_path / "s.json").load()
    pnl = s.record_sell("A", 2, 190_000, commission_pct=0.015, taxed=False, fallback_avg=94_000)
    assert pnl == pytest.approx(on.night_pnl(188_000, 190_000, 0.015, False))
    s.record_buy("B", 10, 950_050)
    pnl2 = s.record_sell("B", 12, 1_140_000, commission_pct=0.015, taxed=True, fallback_avg=94_000)
    assert pnl2 == pytest.approx(on.night_pnl(950_050 + 188_000, 1_140_000, 0.015, True))
    pnl3 = s.record_sell("C", 2, 190_000, commission_pct=0.015, taxed=False)  # 원가를 모르면 매도 단가 → 수수료만
    assert pnl3 == pytest.approx(on.night_pnl(190_000, 190_000, 0.015, False))


def test_forget_clears_without_pnl(tmp_path):
    s = on.OvernightState(tmp_path / "s.json").load()
    s.record_buy("A", 10, 950_050)
    s.forget("A")
    assert s.codes() == [] and s.cost == {} and s.cum_pnl == 0.0
    assert on.OvernightState(tmp_path / "s.json").load().codes() == []


def test_trend_above_uses_last_closes_plus_price():
    closes = [1.0] * 50 + [100.0] * 119
    assert on.trend_above(closes, 101.0) == (True, pytest.approx((119 * 100 + 101) / 120))
    assert on.trend_above(closes, 100.0) == (False, 100.0)  # 같으면 아래
    assert on.trend_above(closes, 99.0)[0] is False
    assert on.trend_above([100.0] * 118, 101.0) is None  # 119개 미만은 판단 못 함
    assert on.trend_above(closes, 0) is None
    assert on.trend_above([100.0] * 4, 101.0, days=5) == (True, pytest.approx(100.2))


def test_sold_cost_matches_record_sell_without_changing_state(tmp_path):
    s = on.OvernightState(tmp_path / "s.json").load()
    s.record_buy("A", 10, 1_000_000)
    assert s.sold_cost("A", 12, 1_200_000, fallback_avg=90_000) == pytest.approx(1_000_000 + 2 * 90_000)
    assert s.sold_cost("A", 4, 400_000) == pytest.approx(400_000)
    assert s.sold_cost("B", 2, 200_000) == pytest.approx(200_000)  # 기록 없음 → 매도 단가 (손익 0)
    assert s.sold_cost("B", 0, 0) == 0.0
    assert s.qty == {"A": 10} and s.cum_pnl == 0.0
    cost = s.sold_cost("A", 12, 1_100_000, fallback_avg=90_000)
    pnl = s.record_sell("A", 12, 1_100_000, commission_pct=0.0, taxed=False, fallback_avg=90_000)
    assert pnl == pytest.approx(1_100_000 - cost)


def test_resume_raises_when_save_fails(tmp_path):
    (tmp_path / "file").write_text("", encoding="utf-8")
    s = on.OvernightState(tmp_path / "file" / "s.json").load()  # 부모가 파일이라 저장 못 함
    s.halted = True
    with pytest.raises(OSError):
        s.resume()  # 성공으로 알리면 다음 세션이 정지로 읽는다
    broken = on.OvernightState(tmp_path / "b.json")
    broken.broken = True
    assert broken._save_locked() is False
    with pytest.raises(OSError):
        broken.resume()


def test_save_failure_is_logged_not_raised(tmp_path, caplog):
    (tmp_path / "file").write_text("", encoding="utf-8")
    s = on.OvernightState(tmp_path / "file" / "s.json").load()  # 부모가 파일이라 폴더를 못 만든다
    with caplog.at_level("ERROR"):
        s.record_buy("A", 1, 100_000)
    assert s.qty == {"A": 1} and "오버나잇 상태 파일 저장 실패" in caplog.text


def test_drawdown_and_resume(tmp_path):
    s = on.OvernightState(tmp_path / "s.json").load()
    assert s.drawdown_pct(1_000_000) == 0.0
    s.record_buy("A", 1, 100_000)
    s.record_sell("A", 1, 110_000, commission_pct=0.0, taxed=False)  # +10,000
    s.record_buy("A", 1, 200_000)
    s.record_sell("A", 1, 50_000, commission_pct=0.0, taxed=False)  # −150,000 → 누적 −140,000
    assert s.cum_pnl == pytest.approx(-140_000) and s.peak_pnl == pytest.approx(10_000)
    assert s.drawdown_pct(1_000_000) == pytest.approx(15.0)
    assert s.drawdown_pct(0) == 0.0
    s.halt("낙폭 15%", "2026-10-30T09:05:00")
    assert s.resume() == pytest.approx(-140_000)
    assert s.drawdown_pct(1_000_000) == 0.0 and s.halted is False and s.halt_reason == ""
    assert on.OvernightState(tmp_path / "s.json").load().peak_pnl == pytest.approx(-140_000)
