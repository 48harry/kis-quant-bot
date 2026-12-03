from dataclasses import fields

import pytest

import main
from strategy_builder.runtime import BOT_STATE, BotSettings
from strategy_builder.runtime import settings as settings_mod
from strategy_builder.runtime.presets import (
    PRESET_FIELDS,
    PRESETS,
    apply_preset,
    get_preset,
    match_preset,
    preset_scalp_params,
)
from strategy_builder.strategies import ScalpParams
from tests.conftest import dashboard_client

MONEY_AND_UNIVERSE = {"max_order_amount", "scalp_order_amount", "max_position_pct", "scalp_max_position_amount",
                      "watchlist", "pairs", "strategy", "trade_reviewer"}


@pytest.mark.parametrize("preset", PRESETS, ids=lambda p: p.key)
def test_preset_is_valid_and_limited(preset):
    assert set(preset.values) <= PRESET_FIELDS and not set(preset.values) & MONEY_AND_UNIVERSE
    assert set(preset.values) == PRESET_FIELDS  # 모든 프리셋이 같은 필드를 채운다 (전환 시 이전 값이 남지 않게)
    s = apply_preset(BotSettings(), preset.key)
    s.validate_for_profile("demo")
    assert preset.values["kill_switch_loss_pct"] <= 3.0  # 기본값보다 느슨하게 하지 않음
    assert preset.values["scalp_take_profit_pct"] > preset.values["scalp_stop_loss_pct"] * 0.99 or \
        preset.values["scalp_mode"] == "reversion"


def test_preset_fields_exist_in_settings():
    names = {f.name for f in fields(BotSettings)}
    assert PRESET_FIELDS <= names


def test_balanced_equals_defaults():
    d = BotSettings()
    assert all(getattr(d, k) == v for k, v in get_preset("balanced").values.items())
    assert match_preset(d) == "balanced"


def test_apply_keeps_money_fields_on_real():
    real = BotSettings.defaults_for("real")
    s = apply_preset(real, "aggressive").validate_for_profile("real")
    for k in MONEY_AND_UNIVERSE:
        assert getattr(s, k) == getattr(real, k)
    assert match_preset(s) == "aggressive" and match_preset(real) is None  # 실전 기본은 하루 20회라 사용자 정의


def test_preset_scalp_params_keeps_order_amount():
    base = ScalpParams(order_amount=90_000)
    p = preset_scalp_params("trend", base)
    assert p.order_amount == 90_000 and p.breakout_sec == 300 and p.take_profit_pct == 0.8


def test_unknown_preset():
    with pytest.raises(KeyError):
        get_preset("nope")


def test_presets_api(tmp_path, monkeypatch):
    monkeypatch.setattr(settings_mod, "DEFAULT_PATH", tmp_path / "s.json")
    monkeypatch.setattr(main, "ENV_DV", "demo")
    monkeypatch.delenv("DASHBOARD_TOKEN", raising=False)
    BOT_STATE.reset()
    from dashboard.app import app
    with dashboard_client(app) as c:
        r = c.get("/api/presets").json()
        assert [p["key"] for p in r["presets"]] == [p.key for p in PRESETS] and r["current"] == "balanced"
        body = c.get("/api/settings").json()["settings"]
        body.update(get_preset("defensive").values)  # 화면이 하는 일: 폼에 채워 저장
        assert c.put("/api/settings", json=body).status_code == 200
        assert c.get("/api/presets").json()["current"] == "defensive"
        assert main.KILL_SWITCH_LOSS_RATE == pytest.approx(-0.02)
    BOT_STATE.reset()


def _old_file(tmp_path, preset_key, **extra):
    """2026-09-30 세부 조정 필드가 생기기 전에 프리셋을 저장한 설정 파일"""
    import json

    from strategy_builder.runtime.presets import LATE_PRESET_FIELDS

    data = {k: v for k, v in get_preset(preset_key).values.items() if k not in LATE_PRESET_FIELDS}
    data.update(extra)
    path = tmp_path / "old.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.mark.parametrize("key", [p.key for p in PRESETS])
def test_old_settings_file_gets_late_fields_from_its_saved_preset(tmp_path, monkeypatch, key):
    monkeypatch.setattr(main, "ENV_DV", "demo")
    monkeypatch.setenv("KIS_ENV", "demo")
    s = BotSettings.load(_old_file(tmp_path, key))
    assert match_preset(s) == key  # 균형형 기본값이 섞이지 않고 저장했던 프리셋 그대로


def test_old_custom_settings_file_keeps_defaults_and_new_files_untouched(tmp_path, monkeypatch):
    import json

    from strategy_builder.runtime.presets import fill_late_preset_fields

    monkeypatch.setenv("KIS_ENV", "demo")
    s = BotSettings.load(_old_file(tmp_path, "trend", scalp_take_profit_pct=0.77))  # 사용자 정의
    assert s.scalp_breakout_min_ticks == BotSettings().scalp_breakout_min_ticks and match_preset(s) is None
    full = dict(get_preset("trend").values, scalp_breakout_min_ticks=5)
    assert fill_late_preset_fields(full) is None and full["scalp_breakout_min_ticks"] == 5
    bad = {k: v for k, v in get_preset("trend").values.items() if k == "scalp_take_profit_pct"}
    bad["scalp_take_profit_pct"] = "x"
    assert fill_late_preset_fields(bad) is None  # 형식 오류는 load 의 from_dict 가 알린다
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(settings_mod.SettingsError):
        BotSettings.load(path)


def test_old_file_with_pre_revision_spread_still_matches_its_preset(tmp_path, monkeypatch):
    """프리셋 값이 나중에 바뀐 필드(스프레드 상한)는 판별에서 빼고, 저장된 값은 그대로 둔다"""
    monkeypatch.setenv("KIS_ENV", "demo")
    s = BotSettings.load(_old_file(tmp_path, "aggressive", scalp_max_spread_pct=0.12))  # 10/07 전 공격형 값
    assert s.scalp_min_range_ticks == get_preset("aggressive").values["scalp_min_range_ticks"]
    assert s.scalp_max_spread_pct == 0.12 and match_preset(s) is None  # 다시 적용하면 새 값
