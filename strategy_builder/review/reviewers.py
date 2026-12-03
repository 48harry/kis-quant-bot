"""
매매 시그널 검토기

- LocalReviewer : 자체 구축 규칙 점수 모델. 네트워크 없이 결정적으로 동작 (기본값).
- PassThroughReviewer : 검토 비활성화 (TRADE_REVIEWER=off).

검토기는 거부권만 가진다. 검토기 예외는 호출자가 거절로 처리한다(fail-closed) — 확인 못 한 매수는 하지 않는다.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import List, Optional, Protocol

from strategy_builder.envutil import env_float, env_str

from .context import TradeContext


@dataclass
class ReviewDecision:
    """검토 결과 1건. 검토기는 거부권만 가지므로 수량·한도는 담지 않는다.

    reasons 는 사후 검증용 판단 근거.
    """

    approved: bool
    confidence: float  # 0~1 (승인 쪽 확신도)
    source: str  # "local" / "off"
    reasons: List[str] = field(default_factory=list)
    latency_ms: float = 0.0

    def summary(self) -> str:
        """한 줄 요약 "[출처] 승인|거절 확신도 - 근거(최대 3개)" (이벤트·로그 분석이 [출처] 를 읽는다)."""
        verdict = "승인" if self.approved else "거절"
        why = "; ".join(self.reasons[:3])
        return f"[{self.source}] {verdict} {self.confidence:.2f}" + (f" - {why}" if why else "")


class TradeReviewer(Protocol):
    """검토기 인터페이스. review 는 예외 대신 거절 결정을 돌려주는 것이 원칙이다 (호출자도 예외는 거절 처리)."""

    name: str

    def review(self, ctx: TradeContext) -> ReviewDecision:
        """시그널 1건을 승인/거절한다."""
        ...


# =============================================================================
# off
# =============================================================================

class PassThroughReviewer:
    """검토 비활성화 (TRADE_REVIEWER=off) - 항상 승인."""

    name = "off"

    def review(self, ctx: TradeContext) -> ReviewDecision:
        """항상 승인 (확신도 1.0)."""
        return ReviewDecision(approved=True, confidence=1.0, source="off", reasons=["검토 비활성화"])


# =============================================================================
# 자체 구축: 규칙 점수 모델
# =============================================================================

# 매수를 즉시 거절할 악재 키워드 (뉴스/공시 제목)
NEGATIVE_NEWS_KEYWORDS = (
    "거래정지", "상장폐지", "상폐", "관리종목", "감사의견", "의견거절", "한정의견",
    "횡령", "배임", "불성실공시", "투자주의", "투자경고", "투자위험", "회생", "파산",
    "부도", "유상증자", "전환사채", "CB 발행", "검찰", "압수수색", "소송",
)


class LocalReviewer:
    """
    평균회귀 매수(RSI 과매도) 시그널용 규칙 점수 모델.

    점수 0.5 에서 시작해 맥락별로 가감하고 threshold 이상이면 승인한다.
    "떨어지는 칼날(급락 지속)", "장기 하락 추세", "과도한 변동성", "수급 이탈", "악재 뉴스"를
    거르는 것이 목적이다. 모든 가감 사유를 reasons 에 남겨 사후 검증이 가능하다.
    """

    name = "local"

    def __init__(self, threshold: float = 0.5) -> None:
        """
        Args:
            threshold: 승인 최소 점수 (0~1, LOCAL_REVIEW_THRESHOLD).
        """
        self.threshold = threshold

    def review(self, ctx: TradeContext) -> ReviewDecision:
        """악재 뉴스는 즉시 거절, 매도는 통과, 매수는 점수(0~1로 자름)가 threshold 이상이면 승인.

        Args:
            ctx: 시그널 시점 시장 스냅샷.

        Returns:
            confidence=점수, reasons=가감 사유 목록인 결정.
        """
        t0 = time.perf_counter()
        score = 0.5
        reasons: List[str] = []

        def adj(delta: float, why: str) -> None:
            """점수를 delta 만큼 가감하고 사유를 남긴다."""
            nonlocal score
            score += delta
            reasons.append(f"{why}({delta:+.2f})")

        # 0) 악재 뉴스는 즉시 거절
        for title in ctx.news_titles:
            hit = next((k for k in NEGATIVE_NEWS_KEYWORDS if k in title), None)
            if hit:
                return ReviewDecision(
                    approved=False, confidence=0.0, source=self.name,
                    reasons=[f"악재 키워드 '{hit}': {title[:40]}"],
                    latency_ms=(time.perf_counter() - t0) * 1000,
                )

        if ctx.action != "BUY":
            return ReviewDecision(True, 1.0, self.name, ["매도는 검토 없이 통과"])

        # 1) 떨어지는 칼날
        if ctx.ret_5d_pct is not None and ctx.ret_5d_pct <= -10:
            adj(-0.20, f"5일 {ctx.ret_5d_pct:.1f}% 급락")
        if ctx.ret_1d_pct is not None and ctx.ret_1d_pct <= -5:
            adj(-0.10, f"당일 {ctx.ret_1d_pct:.1f}% 급락")

        # 2) 추세: 상승 추세 속 눌림목이면 가점, 장기 이탈이면 감점
        if ctx.disparity_ma60 is not None:
            if ctx.disparity_ma60 >= 100:
                adj(+0.10, f"MA60 위 눌림({ctx.disparity_ma60:.0f})")
            elif ctx.disparity_ma60 < 85:
                adj(-0.15, f"MA60 대비 {ctx.disparity_ma60:.0f} 장기 이탈")
        if ctx.drawdown_60d_pct is not None and ctx.drawdown_60d_pct <= -30:
            adj(-0.10, f"60일 고점 대비 {ctx.drawdown_60d_pct:.0f}%")

        # 3) 변동성
        if ctx.atr_pct is not None and ctx.atr_pct >= 6:
            adj(-0.10, f"ATR {ctx.atr_pct:.1f}% 고변동")

        # 4) 과매도 강도: 거래량 동반 투매 후 RSI 극단은 반등 확률 가점
        if ctx.rsi14 is not None and ctx.rsi14 <= 20 and (ctx.volume_ratio or 0) >= 2:
            adj(+0.05, f"거래량 {ctx.volume_ratio:.1f}배 투매 + RSI {ctx.rsi14:.0f}")

        # 5) 수급
        f, i = ctx.foreign_net_5d, ctx.institution_net_5d
        if f is not None and i is not None:
            if f > 0 and i > 0:
                adj(+0.10, "외국인·기관 5일 순매수")
            elif f < 0 and i < 0:
                adj(-0.10, "외국인·기관 5일 순매도")

        # 6) 호가
        if ctx.orderbook_imbalance is not None:
            if ctx.orderbook_imbalance >= 1.2:
                adj(+0.05, f"매수잔량 우위 {ctx.orderbook_imbalance:.2f}")
            elif ctx.orderbook_imbalance <= 0.8:
                adj(-0.05, f"매도잔량 우위 {ctx.orderbook_imbalance:.2f}")

        score = max(0.0, min(1.0, score))
        return ReviewDecision(
            approved=score >= self.threshold,
            confidence=round(score, 3),
            source=self.name,
            reasons=reasons or ["특이사항 없음"],
            latency_ms=(time.perf_counter() - t0) * 1000,
        )


# =============================================================================
# 팩토리
# =============================================================================

def create_reviewer(mode: Optional[str] = None) -> TradeReviewer:
    """
    환경변수로 검토기를 만든다.

        TRADE_REVIEWER          off | local   (기본 local)
        LOCAL_REVIEW_THRESHOLD  기본 0.5

    숫자 설정의 잘못된 값은 경고 후 기본값.

    Args:
        mode: 검토기 종류 (None 이면 TRADE_REVIEWER).

    Returns:
        off → PassThroughReviewer, local → LocalReviewer.

    Raises:
        ValueError: mode 가 off/local 이 아닐 때.
    """
    mode = (mode or env_str("TRADE_REVIEWER", "local")).strip().lower()
    if mode == "off":
        return PassThroughReviewer()
    if mode != "local":
        raise ValueError(f"TRADE_REVIEWER 값이 올바르지 않습니다: {mode!r} (off/local)")
    # 잘못된 값(오타·빈 값·주석)은 경고 후 기본값 - 예전엔 ValueError 로 매일 세션 시작이 실패했다
    return LocalReviewer(threshold=env_float("LOCAL_REVIEW_THRESHOLD", 0.5, 0.0, 1.0))
