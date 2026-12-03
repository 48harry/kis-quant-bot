"""삭제된 설정 필드(진입 금지 구간) 호환 테스트 - 예전 설정 파일이 '깨진 파일'로 처리되지 않아야 한다."""

import json

import pytest

from strategy_builder.runtime import BotSettings, SettingsError
from strategy_builder.runtime.presets import shadow_variants, variant_label
from strategy_builder.strategies import ScalpParams


def test_removed_field_is_dropped_not_fatal(tmp_path):
    """예전 파일의 scalp_no_entry_windows 는 버리고 나머지 값(1회 주문 상한)은 그대로 읽는다."""
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"scalp_no_entry_windows": "09:30-11:00", "max_order_amount": 100000,
                             "scalp_order_amount": 90000}), encoding="utf-8")
    s = BotSettings.load(p)
    assert s.max_order_amount == 100000
    assert "scalp_no_entry_windows" not in s.to_dict()


def test_other_unknown_field_still_rejected():
    """삭제 목록에 없는 모르는 필드는 여전히 오류."""
    with pytest.raises(SettingsError):
        BotSettings.from_dict({"no_such_field": 1})


def test_engine_has_no_entry_windows():
    """엔진 파라미터에서도 사라졌다."""
    assert not hasattr(ScalpParams(), "no_entry_windows")


def test_shadow_variants_have_no_window_variants():
    """섀도 변형에서 종일/구간 변형이 사라지고, 지난 기록의 라벨은 남는다."""
    v = shadow_variants(ScalpParams())
    assert "current_allday" not in v and "current_window" not in v
    assert variant_label("current_allday") == "현재 설정 + 종일 진입(가상)"
    assert variant_label("current_window") == "현재 설정 + 진입 금지 09:30-11:00(가상)"
