"""
매매 시그널 AI 검토기 (Trade Reviewer)

규칙 기반 시그널이 BUY 를 내면, 주문 직전에 시장 맥락을 보고 승인/거절한다.
검토기는 "거부권을 가진 검토자" 이며 수량·한도·킬 스위치는 여전히 코드가 강제한다.

    context.build_trade_context()  → TradeContext (순수 함수, 실시간/리플레이 공용)
    reviewers.LocalReviewer        → 자체 구축 규칙 점수 모델 (무료, 결정적)
    reviewers.create_reviewer()    → 환경변수 TRADE_REVIEWER=off|local 로 선택
    log.DecisionLogger             → 판단 JSONL 로그 (사후 성과 검증용)
"""

from .context import TradeContext, build_trade_context
from .reviewers import (
    LocalReviewer,
    PassThroughReviewer,
    ReviewDecision,
    TradeReviewer,
    create_reviewer,
)

__all__ = [
    "TradeContext",
    "build_trade_context",
    "ReviewDecision",
    "TradeReviewer",
    "LocalReviewer",
    "PassThroughReviewer",
    "create_reviewer",
]
