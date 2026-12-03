"""뉴스 스탠스 운영 설정 4개(news_enabled·한도 3개): 기본값·범위·한도 변환·예전 파일·main 전역 적용."""

import json
import types

import pytest

from strategy_builder.runtime import BotSettings, SettingsError
from strategy_builder.runtime.settings import RESTART_FIELDS
from strategy_builder.strategies.news import NewsLimits

NEWS_FIELDS = ("news_enabled", "news_tilt_max_pct", "news_sat_each_pct", "news_sat_max_pct")


def test_news_defaults_and_limits():
    s = BotSettings()
    assert (s.news_enabled, s.news_limits()) == (True, NewsLimits(10.0, 5.0, 10.0))
    assert s.news_limits() == NewsLimits()  # 설정 기본값 = 한도 클래스 기본값 (한 곳에서 어긋나지 않게)


def test_news_limits_from_fields():
    s = BotSettings.from_dict({"news_tilt_max_pct": 7.5, "news_sat_each_pct": 3, "news_sat_max_pct": "6"})
    assert s.news_limits() == NewsLimits(tilt_max_pct=7.5, sat_each_pct=3.0, sat_max_pct=6.0)
    assert BotSettings.from_dict({"news_enabled": "false"}).news_enabled is False


@pytest.mark.parametrize("field, bad, message", [
    ("news_tilt_max_pct", 21, "스탠스 기울기 한도는 0~20%p"),
    ("news_tilt_max_pct", -0.5, "스탠스 기울기 한도는 0~20%p"),
    ("news_sat_each_pct", -1, "위성 종목당 상한은 0~20%"),
    ("news_sat_each_pct", 20.5, "위성 종목당 상한은 0~20%"),
    ("news_sat_max_pct", 20.5, "위성 합계 상한은 0~20%"),
    ("news_sat_max_pct", -1, "위성 합계 상한은 0~20%"),
])
def test_news_range(field, bad, message):
    with pytest.raises(SettingsError) as e:
        BotSettings.from_dict({field: bad})
    assert e.value.field == field and message in str(e.value)


@pytest.mark.parametrize("field", ["news_tilt_max_pct", "news_sat_each_pct", "news_sat_max_pct"])
@pytest.mark.parametrize("edge", [0, 20])
def test_news_range_edges_are_allowed(field, edge):
    values = {field: edge}
    if field == "news_sat_each_pct":
        values["news_sat_max_pct"] = 20  # 종목당 ≤ 합계
    if field == "news_sat_max_pct":
        values["news_sat_each_pct"] = 0
    s = BotSettings.from_dict(values)
    assert getattr(s, field) == float(edge)


@pytest.mark.parametrize("field", ["news_tilt_max_pct", "news_sat_each_pct", "news_sat_max_pct"])
@pytest.mark.parametrize("bad", [float("nan"), float("inf"), "abc", None, True])
def test_news_limits_reject_non_numbers(field, bad):
    with pytest.raises(SettingsError):
        BotSettings.from_dict({field: bad})


def test_news_validate_rejects_nan_set_directly():
    """from_dict 를 거치지 않은 NaN 도 validate 가 거른다 (범위 비교가 거짓이 됨)."""
    s = BotSettings()
    s.news_sat_max_pct = float("nan")
    with pytest.raises(SettingsError) as e:
        s.validate()
    assert e.value.field == "news_sat_max_pct"


def test_news_enabled_must_be_a_flag():
    with pytest.raises(SettingsError):
        BotSettings.from_dict({"news_enabled": "maybe"})


def test_sat_each_le_total():
    with pytest.raises(SettingsError) as e:
        BotSettings.from_dict({"news_sat_each_pct": 8, "news_sat_max_pct": 5})
    assert e.value.field == "news_sat_each_pct" and "위성 종목당 상한은 합계 상한 이하" in str(e.value)
    BotSettings.from_dict({"news_sat_each_pct": 5, "news_sat_max_pct": 5})  # 같으면 통과


def test_sat_total_zero_means_no_satellites_and_is_valid():
    s = BotSettings.from_dict({"news_sat_each_pct": 0, "news_sat_max_pct": 0})
    assert s.news_limits() == NewsLimits(10.0, 0.0, 0.0)


def test_old_file_without_news_fields_loads_defaults(tmp_path):
    p = tmp_path / "old.json"
    p.write_text(json.dumps({"max_order_amount": 100000, "scalp_order_amount": 90000}), encoding="utf-8")
    s = BotSettings.load(p)
    assert (s.news_enabled, s.news_limits()) == (True, NewsLimits())


def test_news_auto_defaults_by_profile():
    assert BotSettings().news_auto is False
    assert BotSettings.defaults_for("demo").news_auto is False
    assert BotSettings.defaults_for("real").news_auto is True


@pytest.mark.parametrize("env, want", [("real", True), ("demo", False)])
def test_news_auto_old_file_gets_profile_default(tmp_path, monkeypatch, env, want):
    monkeypatch.setenv("KIS_ENV", env)
    p = tmp_path / "old.json"
    p.write_text(json.dumps({"max_order_amount": 100000, "scalp_order_amount": 90000}), encoding="utf-8")
    assert BotSettings.load(p).news_auto is want
    p.write_text(json.dumps({"max_order_amount": 100000, "scalp_order_amount": 90000, "news_auto": not want}), encoding="utf-8")
    assert BotSettings.load(p).news_auto is (not want)  # 파일에 값이 있으면 그대로


def test_news_auto_from_dict():
    assert BotSettings.from_dict({"news_auto": "true"}).news_auto is True
    with pytest.raises(SettingsError):
        BotSettings.from_dict({"news_auto": "maybe"})


def test_news_fields_round_trip_through_save_and_load(tmp_path):
    p = tmp_path / "s.json"
    BotSettings.from_dict({"news_enabled": False, "news_tilt_max_pct": 4, "news_sat_each_pct": 2,
                           "news_sat_max_pct": 3}).save(p)
    s = BotSettings.load(p)
    assert (s.news_enabled, s.news_limits()) == (False, NewsLimits(4.0, 2.0, 3.0))


def test_apply_sets_main_globals():
    m = types.ModuleType("fake_main")
    BotSettings.from_dict({"news_enabled": False, "news_tilt_max_pct": 6, "news_sat_each_pct": 2,
                           "news_sat_max_pct": 4}).apply(m)
    assert m.NEWS_ENABLED is False and m.NEWS_LIMITS == NewsLimits(6.0, 2.0, 4.0)


def test_real_main_has_news_globals_and_apply_updates_them():
    import main

    assert main.NEWS_ENABLED is True and main.NEWS_LIMITS == NewsLimits()
    BotSettings.from_dict({"news_tilt_max_pct": 3}).apply(main)  # 테스트 뒤 conftest 가 되돌린다
    assert main.NEWS_LIMITS.tilt_max_pct == 3.0


def test_news_fields_apply_immediately_not_on_restart():
    assert not set(NEWS_FIELDS) & set(RESTART_FIELDS)
    a = BotSettings()
    b = BotSettings.from_dict({"news_enabled": False, "news_sat_max_pct": 8})
    assert b.diff_requires_restart(a) is False


def test_changes_from_lists_news_fields():
    old = BotSettings()
    new = BotSettings.from_dict({"news_enabled": False, "news_tilt_max_pct": 15})
    assert new.changes_from(old) == ["news_enabled True→False", "news_tilt_max_pct 10.0→15.0"]
