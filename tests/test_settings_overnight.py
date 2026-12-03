"""오버나잇 운영 설정 필드·검사·실전 예산 최대치·main 전역 적용 테스트."""

import json
import types

import pytest

from strategy_builder.runtime import BotSettings, SettingsError
from strategy_builder.runtime.overnight import OvernightLimits


def test_overnight_defaults():
    s = BotSettings()
    assert (s.overnight_enabled, s.overnight_codes, s.overnight_budget, s.overnight_max_drawdown_pct,
            s.overnight_dry_run) == (False, "102110", 1_000_000, 15.0, True)  # 102110 = research-log §2-21 선택
    assert s.overnight_limits() == OvernightLimits(codes=("102110",), budget=1_000_000,
                                                   max_order_amount=s.max_order_amount, max_drawdown_pct=15.0,
                                                   dry_run=True, commission_pct=s.scalp_commission_pct)


def test_codes_are_normalized():
    s = BotSettings.from_dict({"overnight_codes": " 102110 , 148020 "})
    assert s.overnight_codes == "102110,148020"
    assert s.overnight_limits().codes == ("102110", "148020")


def test_codes_must_not_overlap_watchlist_when_enabled():
    with pytest.raises(SettingsError) as e:
        BotSettings.from_dict({"watchlist": {"069500": "KODEX 200"}, "overnight_codes": "069500",
                               "overnight_enabled": True})
    assert e.value.field == "overnight_codes"
    assert "관심종목" in str(e.value) and "069500" in str(e.value)
    off = BotSettings.from_dict({"watchlist": {"102110": "TIGER 200"}, "overnight_codes": "102110"})  # 꺼져 있으면 겹쳐도 됨
    assert off.overnight_enabled is False and "102110" in off.watchlist


@pytest.mark.parametrize("bad", ["12345", "102110,102110", "102110,148020,152100,278530", "1021100"])
def test_codes_format_and_count(bad):
    with pytest.raises(SettingsError) as e:
        BotSettings.from_dict({"overnight_codes": bad})
    assert e.value.field == "overnight_codes"


def test_empty_codes_only_when_disabled():
    assert BotSettings.from_dict({"overnight_codes": ""}).overnight_limits().codes == ()
    with pytest.raises(SettingsError) as e:
        BotSettings.from_dict({"overnight_codes": "", "overnight_enabled": True})
    assert e.value.field == "overnight_codes"


def test_enabled_requires_no_entry_after_up_to_1512():
    with pytest.raises(SettingsError) as e:
        BotSettings.from_dict({"overnight_enabled": True, "scalp_no_entry_after": "15:15"})
    assert e.value.field == "scalp_no_entry_after"
    assert BotSettings.from_dict({"overnight_enabled": True, "scalp_no_entry_after": "15:12"}).overnight_enabled
    assert BotSettings.from_dict({"scalp_no_entry_after": "15:15"}).scalp_no_entry_after == "15:15"  # 꺼짐이면 상관없음


@pytest.mark.parametrize("field,bad", [("overnight_budget", 9_999), ("overnight_budget", 10_000_000_001),
                                       ("overnight_max_drawdown_pct", 4.9), ("overnight_max_drawdown_pct", 30.1)])
def test_budget_and_drawdown_ranges(field, bad):
    with pytest.raises(SettingsError) as e:
        BotSettings.from_dict({field: bad})
    assert e.value.field == field


def test_real_budget_ceiling_from_env(monkeypatch):
    monkeypatch.setenv("OVERNIGHT_MAX_BUDGET", "500000")
    with pytest.raises(SettingsError) as e:
        BotSettings.from_dict({"overnight_budget": 600_000}).validate_for_profile("real")
    assert e.value.field == "overnight_budget" and "OVERNIGHT_MAX_BUDGET" in str(e.value)
    assert BotSettings.from_dict({"overnight_budget": 600_000}).validate_for_profile("demo").overnight_budget == 600_000
    assert BotSettings.defaults_for("real").overnight_budget == 500_000
    assert BotSettings.defaults_for("demo").overnight_budget == 1_000_000


def test_old_real_file_without_overnight_fields_loads_within_ceiling(tmp_path, monkeypatch):
    monkeypatch.setenv("OVERNIGHT_MAX_BUDGET", "500000")
    monkeypatch.setenv("KIS_ENV", "real")
    data = {k: v for k, v in BotSettings.defaults_for("real").to_dict().items() if not k.startswith("overnight_")}
    p = tmp_path / "bot_settings.real.json"
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    assert BotSettings.load(p).overnight_budget == 500_000  # 기본 100만이 최대치에 걸려 파일 전체가 거부되지 않게


def test_apply_sets_main_globals():
    main = types.SimpleNamespace()
    s = BotSettings.from_dict({"overnight_enabled": True, "overnight_budget": 700_000, "overnight_dry_run": False,
                               "max_order_amount": 100_000, "scalp_order_amount": 90_000,
                               "scalp_commission_pct": 0.02, "scalp_no_entry_after": "15:10"})
    s.apply(main)
    assert main.OVERNIGHT_ENABLED is True
    assert main.OVERNIGHT_LIMITS == OvernightLimits(codes=("102110",), budget=700_000, max_order_amount=100_000,
                                                    max_drawdown_pct=15.0, dry_run=False, commission_pct=0.02)


def test_restart_fields_include_overnight_switch():
    a = BotSettings()
    assert a.diff_requires_restart(BotSettings.from_dict({"overnight_enabled": True}))
    assert a.diff_requires_restart(BotSettings.from_dict({"overnight_codes": "148020"}))
    assert not a.diff_requires_restart(BotSettings.from_dict({"overnight_budget": 500_000, "overnight_dry_run": False}))
