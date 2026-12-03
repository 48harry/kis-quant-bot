import json

import numpy as np
import pandas as pd
import pytest

from strategy_builder.review import (
    LocalReviewer,
    PassThroughReviewer,
    build_trade_context,
    create_reviewer,
)
from strategy_builder.review.log import DecisionLogger


def daily(trend: float = 0.0, crash_last: float = 0.0, n: int = 100) -> pd.DataFrame:
    close = 50000 * np.exp(np.cumsum(np.full(n, trend)))
    close[-1] *= 1 + crash_last
    return pd.DataFrame({
        "date": [f"2026{i:04d}" for i in range(n)],
        "open": close, "high": close * 1.01, "low": close * 0.99, "close": close,
        "volume": np.full(n, 100_000.0),
    })


def ctx_for(df, **kw):
    return build_trade_context("069500", "KODEX 200", df, float(df["close"].iloc[-1]),
                               signal_reason="RSI(14)=25", **kw)


# ---------------------------------------------------------------------------
# context
# ---------------------------------------------------------------------------

def test_context_features():
    df = daily(trend=0.002)
    flows = pd.DataFrame({"date": ["1", "2"], "individual": [0, 0], "foreign": [100, 50], "institution": [-10, 30]})
    ctx = ctx_for(df, orderbook={"total_bid_volume": 300, "total_ask_volume": 100},
                  investor_flows=flows, news=[{"title": "호실적 발표"}], position_pct=5)
    assert ctx.disparity_ma60 > 100 and ctx.ret_20d_pct > 0
    assert ctx.orderbook_imbalance == 3.0
    assert ctx.foreign_net_5d == 150 and ctx.institution_net_5d == 20
    assert ctx.news_titles == ["호실적 발표"]
    assert ctx_for(df).orderbook_imbalance is None


# ---------------------------------------------------------------------------
# local reviewer
# ---------------------------------------------------------------------------

def test_local_rejects_negative_news_immediately():
    ctx = ctx_for(daily(trend=0.002), news=[{"title": "○○전자, 횡령 혐의 공시"}])
    d = LocalReviewer().review(ctx)
    assert not d.approved and "횡령" in d.reasons[0]


def test_local_prefers_pullback_in_uptrend_over_falling_knife():
    local = LocalReviewer()
    pullback = local.review(ctx_for(daily(trend=0.003, crash_last=-0.02)))
    knife = local.review(ctx_for(daily(trend=-0.01, crash_last=-0.07)))
    assert pullback.approved and pullback.confidence > knife.confidence
    assert not knife.approved
    assert any("급락" in r for r in knife.reasons)


# ---------------------------------------------------------------------------
# factory / logger
# ---------------------------------------------------------------------------

def test_create_reviewer_modes():
    assert isinstance(create_reviewer("off"), PassThroughReviewer)
    assert isinstance(create_reviewer("local"), LocalReviewer)
    with pytest.raises(ValueError):
        create_reviewer("gpt")


def test_decision_logger_writes_jsonl(tmp_path):
    log = DecisionLogger(tmp_path / "sub" / "d.jsonl")
    ctx = ctx_for(daily())
    log.write(ctx, LocalReviewer().review(ctx), {"env_dv": "demo"})
    rec = json.loads((tmp_path / "sub" / "d.jsonl").read_text(encoding="utf-8").strip())
    assert rec["context"]["stock_code"] == "069500" and rec["env_dv"] == "demo"
    assert "approved" in rec["decision"]
