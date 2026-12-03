import dataclasses

import pytest

from strategy_builder.core.signal import Action, Signal


def make_signal(**kw) -> Signal:
    base = dict(stock_code="069500", stock_name="KODEX 200", action=Action.BUY, strength=0.9, reason="t")
    base.update(kw)
    return Signal(**base)


def test_signal_validation_and_immutability():
    s = make_signal()
    assert s.is_strong() and s.is_actionable()
    with pytest.raises(dataclasses.FrozenInstanceError):
        s.quantity = 2  # type: ignore[misc]
    with pytest.raises(ValueError):
        make_signal(strength=1.5)
    with pytest.raises(ValueError):
        make_signal(stock_code="12345")
    with pytest.raises(TypeError):
        Signal(stock_code="069500", stock_name="x", action=Action.BUY, strength=0.9)  # reason 필수


def test_signal_strength_tiers():
    assert not make_signal(strength=0.4).is_actionable()
    assert make_signal(strength=0.6).is_actionable()
    assert not make_signal(strength=0.6).is_strong()
    assert not make_signal(action=Action.HOLD, strength=1.0).is_actionable()
