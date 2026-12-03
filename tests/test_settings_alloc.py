"""자산배분(alloc) 운영 설정 필드·실전 규칙·main 전역 적용 테스트."""

import types

import pytest

from strategy_builder.runtime import BotSettings, SettingsError, profile
from strategy_builder.strategies.allocation import ALLOC_DEFAULT_SIGNAL, AllocLimits, AllocParams


def test_alloc_defaults_and_strategy_value():
    s = BotSettings.from_dict({"strategy": "alloc"})
    assert s.strategy == "alloc"
    assert ALLOC_DEFAULT_SIGNAL == "ma120"  # 2026-10-21 채택 규칙 결과 (research-log §3)
    assert s.alloc_params() == AllocParams(signal=ALLOC_DEFAULT_SIGNAL)
    assert s.alloc_limits() == AllocLimits()
    assert AllocLimits() == AllocLimits(budget=1_000_000, max_order_amount=300_000, max_trade_pct=100.0,
                                        max_drawdown_pct=15.0, exec_time="15:10", dry_run=True)


def test_alloc_params_from_fields():
    s = BotSettings.from_dict({"alloc_assets": " 069500, 133690 ", "alloc_cash_code": "153130", "alloc_signal": "composite",
                               "alloc_vol_target_pct": 10, "alloc_cov_days": 60, "alloc_band_pct": 3})
    assert s.alloc_assets == "069500,133690"  # 공백 제거해 저장
    assert s.alloc_params() == AllocParams(assets=("069500", "133690"), cash_code="153130", signal="composite",
                                           vol_target=10.0, cov_days=60, band=3.0)
    lim = BotSettings.from_dict({"alloc_dry_run": "false", "alloc_exec_time": "14:50"}).alloc_limits()
    assert lim.dry_run is False and lim.exec_time == "14:50"


@pytest.mark.parametrize("field,bad", [
    ("alloc_assets", "069500,069500"), ("alloc_assets", ""), ("alloc_assets", "1,2"),
    ("alloc_assets", ",".join(f"0695{i:02d}" for i in range(9))), ("alloc_cash_code", "abc"),
    ("alloc_cash_code", "069500"), ("alloc_signal", "rsi"), ("alloc_vol_target_pct", 0), ("alloc_cov_days", 5),
    ("alloc_band_pct", 0.1), ("alloc_exec_time", "15:13"), ("alloc_exec_time", "09:09"), ("alloc_exec_time", "3pm"),
    ("alloc_max_trade_pct", 0), ("alloc_max_drawdown_pct", 60), ("alloc_budget", 5_000),
    ("alloc_max_order_amount", 5_000),
])
def test_alloc_field_validation(field, bad):
    with pytest.raises(SettingsError) as e:
        BotSettings.from_dict({field: bad})
    assert e.value.field == field


def _real(**kw: object) -> BotSettings:
    """실전 규칙을 통과하는 초단타 값(상한 10만원·1회 9만원) 위에 kw 를 얹은 설정."""
    return BotSettings.from_dict({"max_order_amount": 100_000, "scalp_order_amount": 90_000, **kw})


def test_real_alloc_budget_ceiling(monkeypatch):
    monkeypatch.setenv("ALLOC_MAX_BUDGET", "2,000,000")
    assert profile.alloc_budget_ceiling("real") == 2_000_000
    assert profile.alloc_budget_ceiling("demo") == 0
    _real(alloc_budget=2_000_000).validate_for_profile("real")
    with pytest.raises(SettingsError) as e:
        _real(alloc_budget=2_000_001).validate_for_profile("real")
    assert e.value.field == "alloc_budget"
    monkeypatch.delenv("ALLOC_MAX_BUDGET")
    assert profile.alloc_budget_ceiling("real") == 1_000_000
    monkeypatch.setenv("ALLOC_MAX_BUDGET", "백만")  # 못 읽는 값 → 가장 낮은 상한
    assert profile.alloc_budget_ceiling("real") == profile.REAL_DEFAULT_MAX_ORDER_AMOUNT


def test_real_alloc_order_cap_within_max_order_amount(monkeypatch):
    monkeypatch.delenv("MAX_ORDER_AMOUNT", raising=False)
    _real(alloc_max_order_amount=1_000_000).validate_for_profile("real")
    with pytest.raises(SettingsError) as e:
        _real(alloc_max_order_amount=1_000_001).validate_for_profile("real")
    assert e.value.field == "alloc_max_order_amount"
    BotSettings.from_dict({"alloc_max_order_amount": 50_000_000}).validate_for_profile("demo")  # 모의는 최대치 없음


def test_old_real_file_without_alloc_fields_loads_under_low_ceiling(tmp_path, monkeypatch):
    """자산배분 필드가 없는 예전 실전 파일 + MAX_ORDER_AMOUNT 5만원: 기본 30만원이 최대치를 넘어 파일 전체가
    거부되지 않게, 빠진 상한은 최대치 안으로 채운다."""
    import json

    monkeypatch.setenv("KIS_ENV", "real")
    monkeypatch.setenv("MAX_ORDER_AMOUNT", "50000")
    monkeypatch.setenv("ALLOC_MAX_BUDGET", "700000")
    p = tmp_path / "real.json"
    p.write_text(json.dumps({"max_order_amount": 50_000, "scalp_order_amount": 45_000}), encoding="utf-8")
    s = BotSettings.load(p)
    assert (s.alloc_max_order_amount, s.alloc_budget) == (50_000, 700_000)
    d = BotSettings.defaults_for("real")
    assert (d.alloc_max_order_amount, d.alloc_budget) == (50_000, 700_000)


def test_apply_sets_main_alloc_globals():
    m = types.ModuleType("fake_main")
    BotSettings.from_dict({"alloc_budget": 500_000, "alloc_signal": "composite"}).apply(m)
    assert m.ALLOC_LIMITS.budget == 500_000 and m.ALLOC_PARAMS.signal == "composite"


def test_rotation_signal_valid_and_needs_three_assets():
    s = BotSettings.from_dict({"strategy": "alloc", "alloc_signal": "rotation"})
    assert s.alloc_signal == "rotation"
    with pytest.raises(SettingsError) as e:
        BotSettings.from_dict({"strategy": "alloc", "alloc_signal": "rotation", "alloc_assets": "069500,143850"})
    assert e.value.field == "alloc_signal" and "3개" in str(e.value)
    with pytest.raises(SettingsError) as e:
        BotSettings.from_dict({"strategy": "alloc", "alloc_signal": "foo"})
    assert "rotation" in str(e.value)
