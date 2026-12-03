"""
자산배분(alloc) 실행기 - 하루 한 번 목표 비중으로 계좌를 맞춘다 (설계: docs/superpowers/specs/2026-10-21-alloc-strategy-design.md)

하루 일정 (`run_alloc_session` 이 돌린다)
    아침: 위험자산 일봉(어제까지)으로 목표 비중 계획 (`AllocRunner.make_plan`) - 실패하면 실행 시각 전까지 다시.
    실행 시각(기본 15:10): 계좌·호가 → 반올림 목표 주식 수 → 폭을 넘으면 매도 먼저, 그다음 매수 (`rebalance`).
        상대 호가 지정가(매수 = 매도1, 매도 = 매수1), 30초 뒤 미체결 취소 → 새 잔고로 남은 수량 재주문(최대 3번, 15:18 까지).
    장중 10분마다: 고점 대비 낙폭 (`check_drawdown`) - 한도면 대상 종목 전량 매도·정지. 계좌 조회 실패면 1분 뒤 다시.
    마감: 고점 갱신 (`end_of_day`).

KIS 호출은 `KisAllocBroker` 한 곳(조회는 data_fetcher, 주문은 OrderExecutor). 테스트는 같은 메서드를 가진 가짜 브로커를 쓴다.
주문 라운드(`RoundTrader._trade` - 상대 호가 지정가·30초·취소·재주문)는 오버나잇 실행기(runtime/overnight.py)와 함께 쓴다.
매일 '목표 vs 실제 계좌'로 다시 계산하므로 하루를 건너뛰어도 다음 날 맞춰진다. 저장 상태는 `AllocState` 뿐이다.

시그널 모드 (추세 순환 설계: docs/superpowers/specs/2026-11-20-alloc-rotation-design.md §2)
    추세(ma120·composite): 계획 = 그날 점수·변동성 목표 비중. 매수는 1회 주문 상한으로 줄이고 나머지는 다음 날.
    rotation(늘 투자): 오늘을 다음 거래일로 넘겨 가장 최근 월말 결정(blend 상위 2개 50%씩)을 계획으로 쓰고, 결정일·
        3·6·12개월 수익률·blend·순위를 계획 기록에 남긴다 (결정일 blend 가 없으면 = 일봉 부족이면 보류). 매수도 매도처럼
        1회 상한 이하 여러 주문으로 나눠 그날 다 산다(`split_buys`). 뉴스 스탠스는 줄인 몫을 고른 종목에 되돌려 현금을
        만들지 않는다(`stance_weights(fully_invested=True)`). 총 매매 한도·마감·낙폭 한도는 모드와 무관하게 같다.
    재조정은 실행하는 계획의 모드(`Plan.signal`, 빈 값 = 추세)를 따른다 - 장중에 설정의 모드를 바꿔도 그날은 아침 계획대로
        나눠 사기·스탠스를 정하고, 바뀐 모드는 다음 계획부터다.

뉴스 스탠스 (설계: docs/superpowers/specs/2026-10-22-news-stance-design.md §5)
    재조정 때 그 시점의 스탠스(`stance` 소스)가 적용 중이면 계획의 기본 비중을 `stance_weights` 로 기울이고 위성 ETF 를 더한다.
    위성은 대상 종목(`universe`)이라 자산·낙폭·청산에 들어가고, 0주 ↔ 보유 전환이면 폭과 무관하게 재조정을 일으킨다.
    스탠스 쪽에서 무엇이 실패하든 그날은 기본 비중으로 재조정한다(중립). 반영 vs 미반영 주문은 `stance` 줄로 남긴다.
    설정 `news_enabled` 전환은 계좌를 읽을 때 위성 보유만큼 낙폭 고점을 조정하며 반영한다 (`_apply_news_setting`).
    세션 사이(봇 정지 중·자정 재시작)에 바꾼 것도 같다 - 실행기는 상태 파일의 '고점을 잰 설정'에서 시작해 첫 조회 때 바꾼다.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Mapping, Optional, Protocol, Set, Tuple

import pandas as pd

from strategy_builder.core import data_fetcher
from strategy_builder.core.signal import Action, Signal
from strategy_builder.strategies.allocation import (
    ROTATION, AllocLimits, AllocParams, Order, check_weights, max_share, rebalance_orders, rotation_pick, scores,
    signals, target_shares, target_weights,
)
from strategy_builder.strategies.news import (
    NO_TILT, SATELLITE_NAMES, SATELLITES, NewsLimits, describe_tilt, stance_weights,
)

from .alloc_state import AllocState
from .logfiles import DailyJsonlWriter
from .news_stance import DISABLED, INVALID, StanceView
from .state import BOT_STATE

logger = logging.getLogger(__name__)

FILL_WAIT_SEC = 30  # 주문 뒤 체결 확인까지 대기
REORDER_MAX = 3  # 미체결 취소 뒤 재주문 최대 횟수 (첫 주문 제외)
EXEC_DEADLINE = "15:18"  # 이 시각이 지나면 재주문하지 않는다 (15:20 장 마감 동시호가 전, LP 호가가 있는 동안)
SPREAD_MAX_PCT = 0.5  # 매수1~매도1 스프레드가 중간가의 이 % 를 넘는 종목은 그날 건너뜀
JUMP_MAX = 0.25  # 일봉 종가 하루 변화가 이보다 크면 데이터 오류 의심 - 그날 재조정 안 함
LOOKBACK_DAYS = 450  # 일봉 조회 범위(달력일) - 약 300거래일 (252일 모멘텀 + 여유)
STALE_DAYS = 7  # 마지막 봉이 이보다 오래되면 오래된 데이터
LEVEL_SMA_DAYS = 120  # 계획 기록의 기준선(`Plan.sma120`) - 운영 신호 ma120 과 같은 창, 모드와 무관하게 남긴다
DD_WARN_RATIO = (0.5, 0.8)  # 낙폭이 한도의 이 비율을 넘으면 경고 칩 (warning, critical)
PLAN_RETRY_SEC = 600  # 계획 실패 뒤 다시 시도 간격
DD_CHECK_SEC = 600  # 장중 낙폭 점검 간격 (잔고 조회 1번)
DD_RETRY_SEC = 60  # 낙폭 점검의 계좌 조회가 실패하면 다시 점검 간격 (깬 직후·Wi-Fi 끊김 뒤 보호가 10분 늦지 않게)
REBALANCE_RETRY_SEC = 60  # 재조정 시작 때 계좌 조회가 실패하면 다시 시도 간격
STANCE_RETRY_SEC = 0.5  # 재조정 때 스탠스가 invalid 면 이만큼 기다려 한 번 더 읽는다 (일시 읽기 실패로 위성을 팔지 않게)


@dataclass
class Account:
    """계좌 조회 결과. qty·value 는 보유 종목만(수량 > 0), total_eval 은 KIS 총평가금액(예수금 포함), avg 는 평균단가."""

    qty: Dict[str, int]
    value: Dict[str, int]
    total_eval: int
    avg: Dict[str, float] = field(default_factory=dict)


@dataclass
class Quote:
    """최우선 호가 (매수1 bid, 매도1 ask, 현재가 price)."""

    bid: int
    ask: int
    price: int

    @property
    def mid(self) -> float:
        """중간가 (평가·목표 주식 수 계산용)."""
        return (self.bid + self.ask) / 2

    def spread_pct(self) -> float:
        """스프레드(중간가 대비 %)."""
        return (self.ask - self.bid) / self.mid * 100


@dataclass
class Placed:
    """주문 결과. ok=접수됨(order_no), 실패면 uncertain = 접수됐을 수 있음(응답 대기 중 끊김 등)."""

    ok: bool
    uncertain: bool
    order_no: str
    error: str


@dataclass
class Pending:
    """미체결 주문 (취소에 order_no·org_no 필요). side 는 "BUY"/"SELL"."""

    order_no: str
    org_no: str
    code: str
    side: str
    unfilled: int


@dataclass
class Plan:
    """그날 목표 계획 (어제 종가까지의 일봉으로 계산).

    Attributes:
        day: 계획 날짜 YYYY-MM-DD.
        weights: 위험자산 목표 비중.
        scores: 추세 점수 (rotation 은 결정일 blend - 3·6·12개월 수익률 평균).
        signals: {코드: {신호 이름: 0/1}} (rotation 은 빈 dict).
        names: {코드: 종목명}.
        last_bar: 계산에 쓴 마지막 일봉 날짜.
        signal: 계획을 만든 시그널 모드 (그때 params.signal - 기록·화면·스탠스 미리보기가 모드를 안다). 그날 재조정의
            나눠 사기·스탠스 늘 투자도 이 값을 따른다 (빈 값 = 예전 계획 = 추세 규칙).
        decided_on: rotation 결정일(가장 최근 월말) YYYY-MM-DD - 추세 모드는 None.
        momentum: rotation 결정일의 {코드: {"m63","m126","m252","blend"}} (소수 4자리) - 추세 모드는 빈 dict.
        rank: rotation 결정일의 blend 순위 {코드: 1..N} - 추세 모드는 빈 dict.
        close: 마지막 봉 종가 {코드: 원} (소수 2자리) - 점검이 공개 시세 없이 120일선 위치를 보게 (2026-11-25).
        sma120: 마지막 봉까지 120일 단순 이동평균 {코드: 원 또는 None(봉 부족)} - 모드와 무관하게 남긴다.
    """

    day: str
    weights: Dict[str, float]
    scores: Dict[str, float]
    signals: Dict[str, Dict[str, int]]
    names: Dict[str, str]
    last_bar: str
    signal: str = ""
    decided_on: Optional[str] = None
    momentum: Dict[str, Dict[str, float]] = field(default_factory=dict)
    rank: Dict[str, int] = field(default_factory=dict)
    close: Dict[str, float] = field(default_factory=dict)
    sma120: Dict[str, Optional[float]] = field(default_factory=dict)


def price_levels(px: pd.DataFrame, days: int = LEVEL_SMA_DAYS) -> Tuple[Dict[str, float], Dict[str, Optional[float]]]:
    """계획 기록용 마지막 종가와 이동평균 (소수 2자리).

    Args:
        px: 공통 날짜의 종가 (과거 → 최근, 데이터 검사를 통과한 것 - 신호 계산과 같은 표).
        days: 이동평균 창.

    Returns:
        ({코드: 마지막 종가}, {코드: 이동평균 - 봉이 모자라면 None}).
    """
    last = px.iloc[-1]
    ma = px.rolling(days).mean().iloc[-1]
    return ({c: round(float(last[c]), 2) for c in px.columns},
            {c: (None if pd.isna(ma[c]) else round(float(ma[c]), 2)) for c in px.columns})


class AllocBroker(Protocol):
    """실행기가 쓰는 계좌·시세·주문 인터페이스 (`KisAllocBroker`, 테스트의 가짜 브로커)."""

    def daily_closes(self, code: str, start: str, end: str) -> Optional[Tuple[str, pd.Series]]:
        """(종목명, 날짜 인덱스 종가) - 실패 None."""

    def account(self) -> Optional[Account]:
        """계좌 - 실패 None (0주와 구분)."""

    def quote(self, code: str) -> Optional[Quote]:
        """최우선 호가 - 없으면 None."""

    def buyable(self, code: str, price: int) -> int:
        """매수가능금액(원)."""

    def place(self, code: str, side: str, qty: int, price: int, name: str) -> Placed:
        """지정가 주문."""

    def pending(self) -> Optional[List[Pending]]:
        """오늘 미체결 - 실패 None."""

    def cancel(self, p: Pending) -> bool:
        """미체결 취소."""

    def halt_buys(self) -> None:
        """이후 매수 거부 (낙폭 한도)."""


@dataclass(frozen=True)
class _StanceUse:
    """재조정 한 번에 쓸 뉴스 스탠스 판단 - 기록·이벤트에 쓸 값을 미리 평범한 값으로 꺼내 둔다 (뒤에서 예외가 나지 않게).

    Attributes:
        status: 스탠스 상태 (StanceView.status, 소스가 실패했으면 invalid).
        reason: 적용하지 않은 사유 (보기의 사유, 검사·처리 실패 문구) - 적용했으면 빈 문자열.
        created_at: 스탠스 작성 시각 ISO (없으면 None).
        source: 스탠스 출처 scheduled/manual (없으면 None).
        events: 사건 id 목록.
        g: 자산배분 요인 세기 G (기록용).
        core: 기존 종목 비중 (적용 안 하면 기본 비중).
        sats: 위성 비중 (적용 안 하면 빈 dict).
        tilt: 조정 설명 (`describe_tilt`, 적용 안 하면 빈 문자열).
        applied: 조정 비중으로 재조정하는가.
    """

    status: str
    reason: str
    created_at: Optional[str]
    source: Optional[str]
    events: Tuple[str, ...]
    g: Dict[str, float]
    core: Dict[str, float]
    sats: Dict[str, float]
    tilt: str
    applied: bool


@dataclass(frozen=True)
class _StanceNote:
    """stance 기록 한 줄의 필드, 반영 이벤트 (문구, 외부 알림 여부 - 없으면 None), 결과 dict 의 news."""

    record: Dict[str, Any]
    event: Optional[Tuple[str, bool]]
    news: Dict[str, Any]


@dataclass
class _SideLog:
    """한쪽(매도/매수) 실행 기록."""

    sent: Dict[str, int] = field(default_factory=dict)  # 종목 → 보낸 주문 수
    filled: Dict[str, int] = field(default_factory=dict)  # 종목 → 체결 수량
    left: Dict[str, int] = field(default_factory=dict)  # 종목 → 못 채운 수량
    over: Dict[str, int] = field(default_factory=dict)  # 종목 → 목표보다 더 체결된 수량 (늦게 보인 주문·손 매매)
    notes: Dict[str, str] = field(default_factory=dict)  # 종목 → 막힌 사유
    fills: List[Tuple[str, int, int]] = field(default_factory=list)  # 라운드마다 (종목, 체결 수량 = 잔고 차, 주문 가격)
    # 라운드 뒤 계좌 조회가 실패해 체결을 확인 못 한 종목 → (그 라운드 전 계좌 수량, 주문 가격) - 다음 조회에서 정산한다
    unconfirmed: Dict[str, Tuple[int, int]] = field(default_factory=dict)


BUYABLE_FAIL_NOTE = "매수가능 조회 실패"  # 나눠 사기에서 매수가능 조회 실패 (0원과 구분 - 오버나잇은 다시 시도)


class RoundTrader:
    """상대 호가 지정가 주문 라운드 (자산배분·오버나잇 공용, 블로킹 - 세션은 asyncio.to_thread 로 부른다).

    라운드마다 새 잔고로 목표까지 남은 수량을 내고(1회 주문 상한 이하로 나눔), FILL_WAIT_SEC 뒤 우리 미체결을 취소하고
    결과 불명 주문을 확정한 다음 다시 낸다(최대 REORDER_MAX 번 - 마감 시각이 지나거나 정지 요청이면 그만). 1회 주문
    상한(`order_cap`)·매수 나눔(`split_buys`)·정지 요청(`stop_requested`)은 하위 클래스가 정한다.

    Attributes:
        broker: 계좌·시세·주문 (KisAllocBroker 또는 가짜).
        label: 이벤트·로그 문구 앞머리 ("자산배분"·"오버나잇").
        writer: 날짜별 기록기 (None 이면 기록 안 함).
        now: 현재 시각 (테스트 시계).
        sleep: 대기 (테스트 시계 - 정지하면 일찍 깨는 대기도 된다).
        names: 종목명 {코드: 이름} (모르면 코드).
    """

    split_buys = False  # True 면 매수도 매도처럼 1회 상한 이하 여러 주문으로 나눠 한 라운드에 낸다 (그날 다 사야 할 때)

    def __init__(self, broker: AllocBroker, *, label: str, writer: Optional[DailyJsonlWriter] = None,
                 now: Callable[[], datetime] = datetime.now, sleep: Callable[[float], object] = time.sleep) -> None:
        """
        Args:
            broker: 계좌·시세·주문.
            label: 이벤트·로그 문구 앞머리.
            writer: 기록기 (None 이면 기록 안 함).
            now: 현재 시각 (테스트 시계).
            sleep: 대기 (테스트 시계).
        """
        self.broker = broker
        self.label = label
        self.writer = writer
        self.now = now
        self.sleep = sleep
        self.names: Dict[str, str] = {}

    @property
    def order_cap(self) -> int:
        """1회 주문 상한(원) - 하위 클래스가 정한다."""
        raise NotImplementedError

    def stop_requested(self) -> bool:
        """정지 요청이 있으면 True - 다음 라운드를 내지 않는다 (기본은 없음)."""
        return False

    def _buyable(self, code: str, price: int) -> Optional[int]:
        """나눠 사기(`split_buys`)의 매수가능금액 - 실패면 None (기본은 브로커 값 그대로, 실패 0)."""
        return self.broker.buyable(code, price)

    def _today(self) -> str:
        """오늘 YYYY-MM-DD (테스트 시계 기준)."""
        return self.now().date().isoformat()

    def _record(self, kind: str, **data: Any) -> None:
        """날짜별 기록(alloc-·overnight-날짜.jsonl)에 한 줄 (실패해도 매매는 계속)."""
        if self.writer is None:
            return
        try:
            self.writer.write_line(json.dumps({"ts": self.now().isoformat(timespec="seconds"), "kind": kind, **data},
                                              ensure_ascii=False, default=str))
        except Exception:
            logger.exception("%s 기록 실패 (%s)", self.label, kind)

    def _name(self, code: str) -> str:
        """종목명 (모르면 코드)."""
        return self.names.get(code, code)

    def _trade(self, side: str, goal: Dict[str, int], deadline: datetime) -> _SideLog:
        """한쪽 주문을 목표 보유 수량까지 낸다 - 라운드마다 새 잔고로 남은 수량, 미체결은 취소 후 재주문.

        Args:
            side: "SELL" 또는 "BUY".
            goal: 코드 → 목표 보유 수량 (매도면 지금보다 적고, 매수면 많다).
            deadline: 이 시각이 지나면 재주문하지 않는다 (첫 라운드는 낸다). 정지 요청(`stop_requested`)도 같다 -
                앞 라운드의 정리(`_settle`)가 우리 미체결을 취소한 뒤에 멈춘다. 매수는 위험을 늘리므로 첫 라운드 전에도
                정지를 본다 (위험을 줄이는 매도는 첫 라운드를 낸다).

        Returns:
            보낸 주문 수·체결·못 채운 수량·막힌 사유·라운드별 체결(그 라운드 전후 잔고 차와 주문 가격 - 주문 방향의 변화만),
            라운드 뒤 계좌 조회가 실패해 확인 못 한 종목(`unconfirmed`).
        """
        log = _SideLog()
        if not goal:
            return log
        acct = self.broker.account()
        if acct is None:
            log.left = {c: 0 for c in goal}
            log.notes = {c: "계좌 조회 실패" for c in goal}
            return log
        start = {c: acct.qty.get(c, 0) for c in goal}
        blocked: Set[str] = set()
        for rnd in range(REORDER_MAX + 1):
            if rnd and self.now() >= deadline:
                break
            if (rnd or side == "BUY") and self.stop_requested():
                break
            remaining = {c: (acct.qty.get(c, 0) - g if side == "SELL" else g - acct.qty.get(c, 0))
                         for c, g in goal.items() if c not in blocked}
            remaining = {c: n for c, n in remaining.items() if n > 0}
            if not remaining:
                break
            prices: Dict[str, int] = {}
            placed = self._place_round(side, remaining, blocked, log, prices)
            if not placed:
                break
            self.sleep(FILL_WAIT_SEC)
            blocked |= self._settle(placed, acct, side, log)
            before, acct = acct, self.broker.account()
            if acct is None:
                blocked |= set(goal)
                log.notes.update({c: "계좌 조회 실패 - 확인 못 함" for c in goal})
                log.unconfirmed = {c: (before.qty.get(c, 0), p) for c, p in prices.items()}
                break
            for code, price in prices.items():  # 이번 라운드 체결 = 라운드 전후 잔고 차 (상대 호가 지정가라 주문 가격)
                d = acct.qty.get(code, 0) - before.qty.get(code, 0)
                n = d if side == "BUY" else -d  # 반대 방향 변화(그 사이 킬 스위치·수동 매도 등)는 체결이 아니다
                if n > 0:
                    log.fills.append((code, n, price))
        if acct is not None:
            now_qty = {c: acct.qty.get(c, 0) for c in goal}
            log.filled = {c: abs(now_qty[c] - start[c]) for c in goal}
            # 방향을 본다 - 목표보다 더 체결된 것을 '못 채움'으로 보이지 않게 (모의 12/2 1주 초과가 '못 채움 1', research-log §2-43)
            sign = 1 if side == "BUY" else -1
            log.left = {c: (g - now_qty[c]) * sign for c, g in goal.items() if (g - now_qty[c]) * sign > 0}
            log.over = {c: (now_qty[c] - g) * sign for c, g in goal.items() if (now_qty[c] - g) * sign > 0}
        return log

    def _place_round(self, side: str, remaining: Dict[str, int], blocked: Set[str],
                     log: _SideLog, prices: Dict[str, int]) -> List[Tuple[str, Placed]]:
        """한 라운드 주문 (매도는 1회 상한 이하로 나눠 같은 날, 매수는 매수가능금액 안에서 - `split_buys` 면 매수도 나눔).

        prices 에 주문을 낸 종목의 이번 라운드 주문 가격을 남긴다 (`_trade` 의 체결 기록용). 매수는 종목·조각마다
        정지 요청을 보고, 결과 불명 매수 조각이 나오면 그 종목의 나머지 조각은 이번 라운드에 보내지 않는다(두 배 매수 방지).
        """
        placed: List[Tuple[str, Placed]] = []
        cap = self.order_cap
        for code, n in remaining.items():
            if side == "BUY" and self.stop_requested():
                break
            q = self.broker.quote(code)
            if q is None or q.spread_pct() > SPREAD_MAX_PCT:
                blocked.add(code)
                log.notes[code] = "호가 없음" if q is None else f"스프레드 {q.spread_pct():.2f}%"
                continue
            price = q.bid if side == "SELL" else q.ask
            per = int(cap // price)
            if side == "BUY" and not self.split_buys:  # 주문 직전 두 번째 상한 검사 (그때 호가로)
                n = min(n, per, int(self.broker.buyable(code, price) // price))
                if n <= 0:
                    blocked.add(code)
                    log.notes[code] = "매수가능금액 부족"
                    continue
                chunks = [n]
            else:
                if side == "BUY":  # 나눠 사기: 1주가 상한보다 비싸면 살 수 없다 (매도와 달리 위험을 늘리는 주문)
                    if per <= 0:
                        blocked.add(code)
                        log.notes[code] = f"1주 가격 {price:,}원 > 1회 주문 상한 {cap:,}원"
                        continue
                    cash = self._buyable(code, price)
                    if cash is None:
                        blocked.add(code)
                        log.notes[code] = BUYABLE_FAIL_NOTE
                        continue
                    n = min(n, int(cash // price))
                    if n <= 0:
                        blocked.add(code)
                        log.notes[code] = "매수가능금액 부족"
                        continue
                per = max(1, per)  # 1주가 상한보다 비싸도 위험을 줄이는 매도는 1주씩 낸다
                chunks = [per] * (n // per) + ([n % per] if n % per else [])
            for k in chunks:
                if side == "BUY" and self.stop_requested():
                    break
                p = self.broker.place(code, side, k, price, self._name(code))
                log.sent[code] = log.sent.get(code, 0) + 1
                self._record("order", code=code, side=side, qty=k, price=price, ok=p.ok, uncertain=p.uncertain,
                             order_no=p.order_no, error=p.error)
                verb = "매수" if side == "BUY" else "매도"
                if p.ok or p.uncertain:
                    placed.append((code, p))
                    prices[code] = price
                    BOT_STATE.add_event("order", f"{self.label} {verb} {self._name(code)} {k}주 @{price:,}"
                                        + ("" if p.ok else " - 결과 불명, 잔고·미체결로 확인"), ok=p.ok)
                    if side == "BUY" and p.uncertain:  # 늦게 접수될 수 있다 - 남은 조각을 더 보내 두 배가 되지 않게
                        break
                else:
                    blocked.add(code)
                    log.notes[code] = f"주문 거부 {p.error}"
                    BOT_STATE.add_event("order", f"{self.label} {verb} 실패 {self._name(code)} {k}주 - {p.error}",
                                        ok=False)
                    break
        return placed

    def _settle(self, placed: List[Tuple[str, Placed]], before: Account, side: str, log: _SideLog) -> Set[str]:
        """라운드 뒤 정리: 우리 미체결 취소, 결과 불명 주문 확정. 그날 더 보내면 안 되는 종목을 돌려준다.

        결과 불명 주문은 미체결 목록에 있으면 취소 대상, 잔고가 주문 방향으로 움직였으면 체결로 본다. 둘 다 아니면 한 번 더
        기다려 다시 확인한 뒤에야 '안 나감'으로 본다 (늦게 보이는 주문을 다시 보내 두 배가 되지 않게). 조회가 계속 실패하거나
        취소에 실패한 종목은 막는다.

        접수된(주문번호를 받은) 주문도 미체결에 없는데 잔고가 안 움직였으면 조회가 늦게 따라오는 중일 수 있어 한 번 더
        기다려 본다 - 그래도 체결·미체결 어디에도 없으면 그날 그 종목은 더 내지 않는다(덜 사는 쪽이 안전, 사유는 log.notes).
        모의 12/2: 30초 뒤 둘 다 안 보여 다음 라운드가 다시 사서 1주 → 2주 (research-log §2-43).

        나눠 사기(`split_buys`)에서는 같은 종목의 다른 조각이 체결되거나 미체결에 보여도 결과 불명 조각이 설명되지 않으므로,
        잔고 변화로 확정하지 않고 항상 한 번 더 확인·취소한 뒤 그 종목을 이번 매수에서 막는다(덜 사는 쪽이 안전).
        """
        ours = {_order_key(p.order_no) for _, p in placed if p.ok and p.order_no}
        unsure = {c for c, p in placed if p.uncertain}
        codes = {c for c, _ in placed}
        split_unsure = unsure if (self.split_buys and side == "BUY") else set()
        pend = self._pending_retry()
        if pend is None:
            logger.warning("%s 미체결 조회 실패 - %s 는 오늘 더 주문하지 않습니다", self.label, sorted(codes))
            return codes
        # 주문번호 표기가 응답·조회에서 다를 수 있어(앞자리 0) 번호와 함께 '이번 라운드에 같은 방향으로 낸 종목'도 우리 것으로 본다
        # (못 알아보고 남기면 다음 라운드에 다시 내 두 배가 된다 - 그 시각 같은 종목·방향의 수동 주문까지 취소하는 쪽이 낫다)
        failed = self._cancel(pend, ours, unsure | codes, side) | split_unsure
        seen = {x.code for x in pend}
        quiet = {c for c, p in placed if p.ok} - seen - failed  # 접수됐는데 미체결에 없음 - 잔고로 체결을 확인한다
        hidden = split_unsure or (unsure - seen)
        check = quiet | (set() if split_unsure else hidden)
        if check:  # 미체결에 안 보이는 주문: 잔고가 그 방향으로 움직였으면 체결, 아니면 한 번 더 확인
            acct = self.broker.account()
            still = {c for c in check if not _moved(c, before, acct, side)}
            quiet &= still
            if not split_unsure:
                hidden &= still
        if not hidden and not quiet:
            return failed
        self.sleep(FILL_WAIT_SEC)  # 늦게 보이는 주문이 있을 수 있다
        pend = self._pending_retry()
        if pend is None:
            logger.warning("%s 미체결 조회 실패 - %s 는 오늘 더 주문하지 않습니다", self.label, sorted(hidden | quiet))
            return failed | hidden | quiet
        failed |= self._cancel(pend, set(), hidden | quiet, side)
        gone = quiet - {x.code for x in pend} - failed
        if gone:
            acct = self.broker.account()
            gone = {c for c in gone if not _moved(c, before, acct, side)}
        for c in sorted(gone):
            logger.warning("%s %s 주문이 접수됐는데 %d초 뒤에도 체결·미체결에 안 보임 - 오늘 더 주문하지 않습니다",
                           self.label, self._name(c), FILL_WAIT_SEC * 2)
            log.notes[c] = "접수된 주문이 체결·미체결에 안 보임 - 두 배가 되지 않게 다시 안 냄 (계좌 확인)"
        return failed | gone

    def _pending_retry(self) -> Optional[List[Pending]]:
        """미체결 조회 (실패면 한 번 기다려 다시, 그래도 실패면 None)."""
        pend = self.broker.pending()
        if pend is None:
            self.sleep(FILL_WAIT_SEC)
            pend = self.broker.pending()
        return pend

    def _cancel(self, pend: List[Pending], ours: Set[str], codes: Set[str], side: str) -> Set[str]:
        """우리 주문(주문번호) 또는 이번에 낸 종목의 같은 방향 미체결을 취소하고, 취소에 실패한 종목을 돌려준다."""
        mine = [x for x in pend if _order_key(x.order_no) in ours or (x.code in codes and x.side == side)]
        return {x.code for x in mine if not self.broker.cancel(x)}


class AllocRunner(RoundTrader):
    """자산배분 하루 실행 (블로킹 - 세션은 asyncio.to_thread 로 부른다).

    Attributes:
        params: 전략 파라미터 (세션이 설정 변경을 반영해 바꿔 넣는다).
        limits: 실행 한도·일정.
        state: 낙폭 고점·정지·마지막 재조정 상태 파일.
        stance: 그 시점의 뉴스 스탠스 보기를 돌려주는 함수 (None 이면 스탠스 없이 - stance 기록·결과 news 도 없음).
        news_limits: 뉴스 스탠스 기울기·위성 한도 (세션이 설정 변경을 반영해 바꿔 넣는다).
        news_enabled: 지금 적용 중인 설정 `news_enabled`. False 면 위성은 대상 종목이 아니다 - 보유 위성은
            대상 밖 보유로 건드리지 않고 자산·예산에서도 뺀다 (뉴스 기능을 끄면 지금과 똑같이). 세션은 바꾸고 싶은 값을
            `request_news_enabled` 로 남기고, 실행기가 계좌를 읽는 때(세션 시작 알림·재조정·낙폭 점검·마감) 위성 보유만큼
            낙폭 고점을 조정하면서 바꾼다 (`_apply_news_setting`). 처음 값은 상태 파일의 고점을 잰 설정이다(고점이 없으면
            생성자의 `news_enabled`) - 봇이 멈춘 사이 설정을 바꿨어도 첫 조회에서 같은 조정을 거치게.
    """

    def __init__(self, broker: AllocBroker, params: AllocParams, limits: AllocLimits, state: AllocState,
                 writer: Optional[DailyJsonlWriter] = None, now: Callable[[], datetime] = datetime.now,
                 sleep: Callable[[float], None] = time.sleep,
                 stance: Optional[Callable[[], StanceView]] = None, news_enabled: bool = True, *,
                 stop: Optional[Callable[[], bool]] = None) -> None:
        """
        Args:
            broker: 계좌·시세·주문 (KisAllocBroker 또는 가짜).
            params: 전략 파라미터.
            limits: 실행 한도.
            state: 상태 파일.
            writer: logs/<env>/alloc-날짜.jsonl 기록기 (None 이면 기록 안 함).
            now: 현재 시각 (테스트 시계).
            sleep: 대기 (테스트 시계).
            stance: 뉴스 스탠스 소스 (재조정·계획 때 부른다 - main 은 그때 파일을 읽는 `NEWS.view`).
            news_enabled: 지금 저장된 설정 `news_enabled` (False 면 위성을 대상 종목에 넣지 않는다). 상태 파일의 고점을 다른
                설정으로 쟀으면 첫 계좌 조회 때 고점을 조정하며 이 값으로 바꾼다.
            stop: 정지 요청 여부를 돌려주는 함수 (`stop_requested` - None 이면 정지 요청 없음). main 은 세션의
                `stop_event.is_set` 을 넣는다.
        """
        super().__init__(broker, label="자산배분", writer=writer, now=now, sleep=sleep)
        self._stop = stop
        self.params = params
        self.limits = limits
        self.state = state
        self.stance = stance
        self.news_limits = NewsLimits()
        measured = state.peak_news_enabled  # 고점을 잰 설정 (세션 사이에 바뀌었으면 첫 조회 때 고점을 조정하며 바꾼다)
        self.news_enabled = measured if measured is not None else bool(news_enabled)
        self._news_wanted = bool(news_enabled)  # 세션이 바꾸려는 설정 값 (계좌를 읽을 때 반영)
        self.names: Dict[str, str] = dict(SATELLITE_NAMES)  # 위성은 일봉을 안 받으므로 이름표로 (위험자산은 계획이 덮음)
        self._exec_signal = ""  # 재조정이 실행 중인 계획의 모드 ("" = 재조정 밖 → 추세 규칙)
        self._liquidating = False  # 낙폭 한도 청산 중 (그동안 정지 요청을 보지 않는다 - `stop_requested`)

    @property
    def order_cap(self) -> int:
        """1회 주문 상한(원) - 설정 `alloc_max_order_amount`.

        추세 모드: 매수는 한 주문으로 줄이고 나머지는 다음 날 / rotation: 상한 이하 여러 주문으로 그날 (`split_buys`).
        """
        return self.limits.max_order_amount

    @property
    def split_buys(self) -> bool:
        """매수도 1회 상한 이하 여러 주문으로 나눠 그날 다 사는가 - 실행 중인 계획이 rotation 일 때만 (설계 2026-11-20 §2-2).

        `RoundTrader.split_buys` 클래스 속성을 덮는다. 지금 설정(`params`)이 아니라 재조정이 실행하는 계획의 모드를 따른다
        (`rebalance` 가 그 동안만 남긴다) - 장중에 모드를 바꿔도 그날은 아침 계획대로, 바뀐 모드는 다음 계획부터 (§5).
        재조정 밖(낙폭 청산 등)은 추세 규칙(끔).
        """
        return self._exec_signal == ROTATION

    def stop_requested(self) -> bool:
        """정지 요청이 있으면 True - 15:10 재조정 중 대시보드 '정지'가 남은 주문을 멈추게 한다 (모든 모드).

        `RoundTrader` 규칙 그대로(오버나잇과 같음): 매수 라운드·종목·조각과 재주문 라운드를 더 내지 않고, 위험을 줄이는 매도는
        첫 라운드를 낸다. 이미 낸 주문은 그 라운드의 정리(30초 뒤)가 미체결을 취소한다. 생성자의 `stop` 이 없으면 False.
        main 이 넣는 세션의 `stop_event.is_set` 은 워커 스레드에서 불러도 플래그만 읽는다 (이벤트 루프를 건드리지 않음).
        낙폭 한도 청산(`liquidate`) 중에는 False - 보호 매도라 정지 연결(2026-11-21) 전처럼 재주문까지 끝까지 낸다(실전 안전장치 유지).
        """
        if self._liquidating:
            return False
        return bool(self._stop()) if self._stop is not None else False

    # -- 뉴스 설정 전환 ---------------------------------------------------------

    @property
    def news_enabled_wanted(self) -> bool:
        """세션이 마지막으로 넣은 설정 `news_enabled` (아직 반영 전일 수 있다)."""
        return self._news_wanted

    def request_news_enabled(self, flag: bool) -> None:
        """설정 `news_enabled` 를 바꾸려 한다고 남긴다 (세션 루프가 매 회 부른다 - KIS 호출 없음).

        바로 바꾸지 않는 이유: 위성 보유가 있으면 대상 종목이 바뀌어 자산이 위성 몫만큼 뛰는데 고점은 예전 대상 종목으로 잰
        값이라, 다음 낙폭 점검에서 가짜 낙폭(끔) 또는 가짜 회복(켬)이 생긴다. 실제 전환은 계좌를 읽는 재조정·낙폭 점검·마감이
        고점을 같은 비율로 조정하며 한다 (`_apply_news_setting`).

        Args:
            flag: 설정 `news_enabled`.
        """
        self._news_wanted = bool(flag)

    def _apply_news_setting(self, acct: Account) -> None:
        """남겨 둔 설정 `news_enabled` 를 반영한다 - 같은 계좌 조회로 전환 전후 자산을 재 낙폭 고점을 같은 비율로 조정.

        전환 전후 자산이 같으면(위성 보유 없음) 조용히 바꾼다. 고점이 없거나 전환 전 자산이 0 이하면 조정 없이 바꾼다
        (고점이 없으면 지금 자산이 고점이 된다). 조정하지 않을 때도 상태 파일에는 고점이 새 설정을 따른다고 남긴다.
        계좌 조회가 실패한 호출에서는 부르지 않는다 - 예전 설정으로 다음 조회를 기다린다.
        고점 조정은 낙폭 한도(실제 돈의 안전장치) 기준을 바꾸므로 이벤트는 외부 알림도 보낸다.

        Args:
            acct: 방금 읽은 계좌.
        """
        wanted = self._news_wanted  # 세션 스레드가 바꿀 수 있어 한 번만 읽는다
        if wanted == self.news_enabled:
            return
        eq_old = self.equity(acct)
        self.news_enabled = wanted
        eq_new = self.equity(acct)
        old_peak = self.state.peak
        if not old_peak or eq_old <= 0 or eq_new == eq_old:
            self.state.mark_peak_news_enabled(wanted)
            return
        self.state.rebase_peak(eq_new / eq_old, self._today(), wanted)
        new_peak = self.state.peak
        new_text = f"{new_peak:,.0f}원" if new_peak is not None else "없음 (다음 측정값이 고점)"
        old_text = f"{old_peak:,.0f}" + ("" if new_peak is not None else "원")
        msg = f"뉴스 스탠스 설정 변경({'켬' if wanted else '끔'}) - 위성 보유 반영해 낙폭 고점 조정: {old_text} → {new_text}"
        logger.info(msg)
        BOT_STATE.add_event("system", msg, notify=True)
        BOT_STATE.update_alloc(peak=new_peak)
        self._record("peak_rebase", enabled=wanted, old_peak=old_peak, new_peak=new_peak, factor=eq_new / eq_old,
                     equity_before=eq_old, equity_after=eq_new)

    # -- 공용 -----------------------------------------------------------------

    def _core_universe(self) -> List[str]:
        """위험자산 + 현금 ETF(있으면) - 뉴스 위성을 뺀 원래 대상 종목."""
        return list(self.params.assets) + ([self.params.cash_code] if self.params.cash_code else [])

    def _satellites(self) -> List[str]:
        """뉴스 위성 후보 코드 (`SATELLITES` 순서) - 위험자산·현금 ETF 로 설정한 종목은 그쪽으로만 센다(두 번 세지 않게).

        설정 `news_enabled` 가 꺼져 있으면 없다 (위성은 대상 종목이 아니다).
        """
        if not self.news_enabled:
            return []
        core = set(self._core_universe())
        return [c for c in SATELLITES.values() if c not in core]

    def universe(self) -> List[str]:
        """대상 종목 = 위험자산 + 현금 ETF(있으면) + (뉴스 켬이면) 위성 후보 전부 (자산·낙폭·청산·대상 밖 판정 - 설계 §5-4).

        뉴스가 켜져 있으면 위성 보유는 스탠스가 없거나 오늘 꺼도 대상 종목이라 다음 재조정에서 목표 0 으로 판다(방치하지 않음).
        설정으로 끄면 위성은 대상 밖 보유 - 건드리지 않고 자산·예산에서도 뺀다 (뉴스 기능 이전과 같은 대상).
        """
        return self._core_universe() + self._satellites()

    def equity(self, acct: Account) -> float:
        """자산배분 자산 = 총평가금액 − 대상 밖 보유 평가액 (초단타 잔여·사용자 보유분은 빼고 본다)."""
        uni = set(self.universe())
        return float(acct.total_eval - sum(v for c, v in acct.value.items() if c not in uni))

    # -- 계획 -----------------------------------------------------------------

    def make_plan(self) -> Optional[Plan]:
        """어제까지의 일봉으로 그날 목표 비중을 계산한다. 데이터가 이상하면 None (그날 재조정 안 함).

        검사: 종목별 일봉 조회 성공, 종목마다 마지막 봉 날짜가 같음, 마지막 봉이 오늘보다 앞이고 7일 이내,
        조회 구간에 하루 ±25% 넘는 종가 변화 없음, 목표 비중 규칙(check_weights). rotation 은 결정일 모멘텀 준비와
        종목당 1/2 상한을 본다 (`_rotation_plan`).

        Returns:
            Plan, 보류면 None (system 이벤트로 사유).
        """
        today = self.now().date()
        start = (today - timedelta(days=LOOKBACK_DAYS)).strftime("%Y%m%d")
        end = (today - timedelta(days=1)).strftime("%Y%m%d")
        assets = list(self.params.assets)
        closes: Dict[str, pd.Series] = {}
        for code in assets:
            got = self.broker.daily_closes(code, start, end)
            if got is None or got[1].empty:
                return self._hold_plan(f"일봉 조회 실패: {code}")
            name, s = got
            self.names[code] = name or code
            s = s[s.index.date < today].sort_index()  # 오늘(진행 중) 봉은 쓰지 않는다
            if s.empty:
                return self._hold_plan(f"일봉 조회 실패: {code} (어제까지 봉 없음)")
            closes[code] = s
        lasts = {c: s.index[-1].date() for c, s in closes.items()}
        if len(set(lasts.values())) > 1:
            return self._hold_plan("종목마다 마지막 봉 날짜가 다름 (" +
                                   ", ".join(f"{c} {d}" for c, d in lasts.items()) + ")")
        last = next(iter(lasts.values()))
        if (today - last).days > STALE_DAYS:
            return self._hold_plan(f"오래된 일봉 (마지막 {last})")
        px = pd.DataFrame(closes).sort_index().dropna()
        jumps = px.pct_change(fill_method=None).abs()
        if (jumps > JUMP_MAX).any().any():
            code = jumps.max().idxmax()
            day = jumps[code].idxmax()
            return self._hold_plan(f"종가 급변 ±{JUMP_MAX:.0%} 초과 ({code} {day:%Y-%m-%d} {jumps[code].max():+.0%})"
                                   " - 데이터 오류 의심")
        close, sma = price_levels(px[assets])
        if self.params.signal == ROTATION:
            return self._rotation_plan(px, today, last, close, sma)
        w = target_weights(px, self.params).iloc[-1][assets]
        try:
            check_weights(w, len(assets))
        except ValueError as e:
            return self._hold_plan(f"목표 비중 이상: {e}")
        sigs = signals(px, self.params.signal)
        sc = scores(px, self.params.signal).iloc[-1]
        plan = Plan(day=today.isoformat(), weights={c: round(float(w[c]), 6) for c in assets},
                    scores={c: (None if pd.isna(sc[c]) else round(float(sc[c]), 4)) for c in assets},
                    signals={c: {k: int(v[c].iloc[-1]) for k, v in sigs.items() if pd.notna(v[c].iloc[-1])}
                             for c in assets},
                    names={c: self._name(c) for c in assets}, last_bar=last.isoformat(), signal=self.params.signal,
                    close=close, sma120=sma)
        return self._publish_plan(plan, f"{self.params.signal}, {plan.last_bar} 종가")

    def _rotation_plan(self, px: pd.DataFrame, today: date, last: date, close: Dict[str, float],
                       sma: Dict[str, Optional[float]]) -> Optional[Plan]:
        """rotation 계획 - 가장 최근 월말 결정(blend 상위 2개 50%씩)과 그 근거를 남긴다 (설계 2026-11-20 §2-1).

        오늘을 다음 거래일로 넘겨 마지막 봉(어제)이 월말인지 정한다 - 그달 첫 거래일 아침이면 어제 종가로 새로 결정한다.
        결정일 blend 가 하나라도 없거나(252일 수익률을 낼 일봉 부족 - 계산은 공통 날짜만 쓰므로 신규 ETF 하나만 짧아도)
        월말이 아예 없으면 보류한다 (아무것도 사지 않는다). 추세 신호·점수(`signals`·`scores`)는 부르지 않는다 -
        scores 는 결정일 blend, signals 는 빈 dict. 이번 결정이 바로 전 월말 결정과 고른 종목이 다르면 그달 모든 계획의
        이벤트에 교체를 붙인다 (2026-11-21 최종 검토: 첫 거래일만이면 그날을 놓쳤을 때 교체가 보이지 않는다 - PC 대기·계획
        보류 등. 전 월말 결정이 없으면(첫 결정) 붙이지 않는다. 알림은 재조정 결과가 보낸다).

        Args:
            px: 공통 날짜의 위험자산 종가 (데이터 검사를 통과한 것).
            today: 계획 날짜 (= 마지막 봉의 다음 거래일).
            last: 마지막 봉 날짜.
            close: 마지막 종가 (`price_levels`).
            sma: 120일선 (`price_levels`).

        Returns:
            Plan, 보류면 None (system 이벤트로 사유).
        """
        prm = self.params
        assets = list(prm.assets)
        w = target_weights(px, prm, next_day=today).iloc[-1][assets]
        pick = rotation_pick(px, assets, next_day=today)
        if not pick.picks:
            when = "월말 결정 없음" if pick.decided_on is None else f"결정일 {pick.decided_on:%Y-%m-%d}"
            return self._hold_plan(f"모멘텀 준비 전 - 일봉 부족 ({when})")
        try:
            check_weights(w, len(assets), cap=max_share(prm))
        except ValueError as e:
            return self._hold_plan(f"목표 비중 이상: {e}")
        decided = f"{pick.decided_on:%Y-%m-%d}"
        plan = Plan(day=today.isoformat(), weights={c: round(float(w[c]), 6) for c in assets},
                    scores={c: round(pick.momentum[c]["blend"], 4) for c in assets}, signals={},
                    names={c: self._name(c) for c in assets}, last_bar=last.isoformat(), signal=prm.signal,
                    decided_on=decided,
                    momentum={c: {k: round(v, 4) for k, v in pick.momentum[c].items()} for c in assets},
                    rank=dict(pick.rank), close=close, sma120=sma)
        swap = ""
        if pick.previous and set(pick.previous) != set(pick.picks):
            swap = (" · 이번 달 교체: " + ", ".join(self._name(c) for c in pick.previous)
                    + " → " + ", ".join(self._name(c) for c in pick.picks))
        return self._publish_plan(plan, f"{prm.signal}, {plan.last_bar} 종가 · 결정 {decided}", swap)

    def _publish_plan(self, plan: Plan, head: str, note: str = "") -> Plan:
        """계획을 기록(`plan` 줄)·화면(`BOT_STATE`)·이벤트 "자산배분 계획 (<head>): <종목 비중…><note><미리보기>" 로 남긴다.

        Args:
            plan: 검사를 통과한 계획.
            head: 괄호 안 머리말 (모드, 마지막 봉 종가 - rotation 은 결정일도).
            note: 종목 비중 뒤에 붙일 말 (rotation 의 이번 달 교체, 없으면 빈 문자열).

        Returns:
            plan 그대로.
        """
        self._record("plan", **asdict(plan), params=asdict(self.params))
        # 위성 이름표는 위성이 대상 종목일 때만 (뉴스 끔이면 빈 dict - 화면이 위성을 자산배분 대상으로 보이지 않게,
        # 위험자산·현금 ETF 로 설정한 위성 코드도 빼서 위성으로 표시되지 않게)
        sats = {c: SATELLITE_NAMES[c] for c in self._satellites()}
        BOT_STATE.update_alloc(plan=asdict(plan), signal=self.params.signal, satellites=sats)
        text = ", ".join(f"{self._name(c)} {w:.0%}" for c, w in plan.weights.items())
        BOT_STATE.add_event("system", f"자산배분 계획 ({head}): {text}{note}" + self._plan_preview(plan))
        return plan

    def _plan_preview(self, plan: Plan) -> str:
        """계획 이벤트 끝에 붙일 '지금 스탠스라면' 조정 미리보기 (주문 없음, 설계 §5-1).

        소스가 있고 뉴스 설정이 켜져 있고 스탠스가 적용 중이며 조정 비중이 검사를 통과할 때만. 무엇이 실패해도 미리보기 없이 계속한다.

        Returns:
            " · 뉴스 스탠스 반영 시: <조정 설명>" 또는 빈 문자열.
        """
        if self.stance is None or not self.news_enabled:
            return ""
        try:
            view = self.stance()
            if not view.active:
                return ""
            core, sats, error = self._adjusted(plan.weights, view.alloc, fully_invested=plan.signal == ROTATION)
            if error:
                return ""
            return " · 뉴스 스탠스 반영 시: " + describe_tilt(plan.weights, core, sats, self.names)
        except Exception:
            logger.exception("뉴스 스탠스 계획 미리보기 실패 - 미리보기 없이 계속")
            return ""

    def _adjusted(self, base_core: Mapping[str, float], g: Mapping[str, float], *,
                  fully_invested: bool) -> Tuple[Dict[str, float], Dict[str, float], str]:
        """`stance_weights`(조정 → 검사 → 실패면 기본) + 현금 ETF 로 설정한 위성 종목은 위성에서 뺀다.

        빼는 것은 비중을 줄이기만 하므로 검사 결과는 그대로 유효하다 (그 종목은 현금 ETF 로 나머지 비중을 받는다).

        Args:
            base_core: 기본 비중 (위험자산만).
            g: 자산배분 요인 세기 G.
            fully_invested: 줄인 몫을 고른 종목에 되돌려 현금을 만들지 않는다 - 기본 비중을 낸 계획이 rotation 일 때
                (재조정·계획 미리보기 모두 그 계획의 `signal` 로 정한다, 빈 값 = 추세).

        Returns:
            (기존 종목 비중, 위성 비중, 오류 - 성공이면 빈 문자열).
        """
        core, sats, error = stance_weights(base_core, g, self.news_limits, fully_invested=fully_invested)
        allowed = set(self._satellites())
        return core, {c: w for c, w in sats.items() if c in allowed}, error

    def _hold_plan(self, why: str) -> None:
        """계획 보류 이벤트·기록 (세션이 실행 시각 전까지 다시 시도한다)."""
        msg = f"자산배분 계획 보류 - {why}"
        logger.warning(msg)
        self._record("plan_failed", reason=why)
        BOT_STATE.add_event("system", msg)
        return None

    # -- 재조정 ---------------------------------------------------------------

    def rebalance(self, plan: Plan) -> Dict[str, Any]:
        """실행 시각의 재조정 한 번 (스펙 §2-2). 그날 다시 하지 않도록 끝나면 state.last_rebalance 를 남긴다.

        순서: 계좌 → 바뀐 뉴스 설정 반영(고점 조정, `_apply_news_setting`) → (dry run 아니면) 대상 종목의 남은 미체결 취소
        (`_cancel_leftovers` - 취소했으면 계좌를 다시 읽음) → 계획의 기본 비중 → (스탠스 소스가 있으면) 그때 스탠스로 조정 비중(검사 실패·예외면 기본 비중) →
        호가를 물을 종목(위험자산 + 현금 ETF + 보유 중이거나 목표가 있는 위성) → 목표 주식 수·주문(기본 비중으로도 한 번 더 -
        '스탠스 없었으면 냈을 주문') → stance 기록·이벤트 → 상한·dry run·매도 먼저 주문 (기존 흐름 그대로).

        그날 실행은 이 계획의 모드를 따른다 (설계 2026-11-20 §5 - 설정의 모드 변경은 다음 계획부터): 계획의 `signal` 이
        rotation 이면 나눠 사기(`split_buys`)와 스탠스 늘 투자(`fully_invested`), 아니면(추세·빈 값 = 예전 계획) 추세 규칙.

        Args:
            plan: 그날 계획.

        Returns:
            결과 dict - status: "none"(폭 안) | "dry_run" | "done" | "partial"(일부 못 채움) |
            "retry"(계좌·미체결 조회 실패, 남은 미체결 취소 실패 - reason 에 사유, 세션이 잠시 뒤 다시 부른다,
            결과 기록 안 함). 스탠스 소스가 있으면
            news: {status, reason, created_at, tilt}.
        """
        self._exec_signal = plan.signal  # 주문 라운드(`split_buys`)·상한(`_apply_caps`)이 이 재조정 동안 계획의 모드를 본다
        try:
            return self._rebalance(plan)
        finally:
            self._exec_signal = ""

    def _rebalance(self, plan: Plan) -> Dict[str, Any]:
        """`rebalance` 본문 (실행 중인 계획의 모드는 `_exec_signal` - 나눠 사기 판단용).

        Args:
            plan: 그날 계획.

        Returns:
            `rebalance` 의 결과 dict.
        """
        lim, prm = self.limits, self.params
        self.names.update(plan.names)
        acct = self.broker.account()
        if acct is None:
            BOT_STATE.add_event("system", "자산배분 재조정 보류 - 계좌 조회 실패 (잠시 뒤 다시)")
            return {"status": "retry", "reason": "계좌 조회 실패"}
        self._apply_news_setting(acct)
        if not lim.dry_run:  # dry run 은 주문을 내지 않는 모드라 취소도 하지 않는다
            cancelled, why = self._cancel_leftovers(set(self.universe()))
            if cancelled and not why:
                acct = self.broker.account()  # 취소가 닿기 전에 체결된 앞선 주문 몫까지 새 잔고로 센다
                if acct is None:
                    why = "계좌 조회 실패"
            if why:
                BOT_STATE.add_event("system", f"자산배분 재조정 보류 - {why} (잠시 뒤 다시)")
                return {"status": "retry", "reason": why}
        eq = self.equity(acct)
        budget = min(float(lim.budget), eq)
        base_core = {c: plan.weights.get(c, 0.0) for c in prm.assets}
        use = (self._stance_use(base_core, fully_invested=plan.signal == ROTATION)
               if self.stance is not None else None)
        wanted = use.sats if use is not None else {}
        sat_codes = [c for c in self._satellites() if acct.qty.get(c, 0) > 0 or wanted.get(c, 0.0) > 0]
        uni = self._core_universe() + sat_codes
        held = {c: acct.qty.get(c, 0) for c in uni}
        skipped: Dict[str, str] = {}
        prices: Dict[str, float] = {}
        quotes: Dict[str, Quote] = {}
        for c in uni:
            q = self.broker.quote(c)
            if q is None:
                skipped[c] = "호가 없음"
            elif q.spread_pct() > SPREAD_MAX_PCT:
                skipped[c] = f"스프레드 {q.spread_pct():.2f}% > {SPREAD_MAX_PCT}%"
            else:
                prices[c], quotes[c] = q.mid, q
        band_prices = dict(prices)
        for c in skipped:  # 건너뛴 종목은 그대로 둔다 (가격이 없다고 0주 목표가 되어 팔리지 않게)
            band_prices[c] = acct.value.get(c, 0) / held[c] if held[c] else 0.0
        base_weights = self._weights(base_core, {}, sat_codes)
        base_target, base_orders = self._targets(base_weights, prices, band_prices, skipped, held, budget, sat_codes)
        weights, target, orders = base_weights, base_target, base_orders
        note: Optional[_StanceNote] = None
        if use is not None:
            try:
                if use.applied:
                    weights = self._weights(use.core, use.sats, sat_codes)
                    target, orders = self._targets(weights, prices, band_prices, skipped, held, budget, sat_codes,
                                                   base=(base_weights, base_target))
                note = self._stance_note(use, sat_codes, base_weights, weights, base_orders, orders)
            except Exception as e:  # 스탠스 때문에 재조정을 깨지 않는다 - 기본 비중의 목표·주문으로
                weights, target, orders = base_weights, base_target, base_orders
                try:
                    use = self._stance_failed(use, base_core, e)
                    note = self._stance_note(use, sat_codes, base_weights, weights, base_orders, orders)
                except Exception:  # 대체 기록마저 실패하면 stance 기록 없이 기본 비중으로 계속
                    logger.exception("뉴스 스탠스 대체 기록 실패 - stance 기록 없이 기본 비중으로 재조정")
                    note = None
        base = {"budget": round(budget), "equity": round(eq), "held": held, "target": target, "skipped": skipped,
                "weights": weights, "prices": prices}  # prices = 목표 주식 수를 낸 호가 중간가 (건너뛴 종목 빼고)
        if note is not None:
            self._record("stance", **note.record)
            if note.event is not None:
                BOT_STATE.add_event("system", note.event[0], notify=note.event[1])
            base["news"] = note.news
        if not orders:
            return self._finish("none", base, "재조정 폭 안 - 주문 없음")
        capped, notes = self._apply_caps(orders, quotes, budget)
        base.update(orders=[asdict(o) for o in capped], notes=notes)
        if lim.dry_run:
            for o in capped:
                self._record("dry_order", **asdict(o), price=prices[o.code])
            return self._finish("dry_run", base, "dry run - 주문 " + _orders_text(capped, self.names))
        deadline = datetime.combine(self.now().date(), datetime.strptime(EXEC_DEADLINE, "%H:%M").time())
        sells = {o.code: held[o.code] - o.qty for o in capped if o.side == "SELL"}
        s_log = self._trade("SELL", sells, deadline)
        after_sell = self.broker.account()
        buys: Dict[str, int] = {}
        if after_sell is not None:
            buys = {o.code: after_sell.qty.get(o.code, 0) + o.qty for o in capped if o.side == "BUY"}
        else:
            notes.update({o.code: "매도 뒤 계좌 조회 실패 - 매수 생략" for o in capped if o.side == "BUY"})
        b_log = self._trade("BUY", buys, deadline) if buys else _SideLog()
        final = self.broker.account()
        base.update(after=({c: final.qty.get(c, 0) for c in uni} if final else None),
                    sell=asdict(s_log), buy=asdict(b_log))
        short = {**s_log.left, **b_log.left}
        over = {**s_log.over, **b_log.over}
        missed = any(o.side == "BUY" for o in capped) and after_sell is None
        # 못 채운 수량·목표보다 더 체결·상한으로 줄인 주문·막힌 종목(호가·거부·조회 실패로 확인 못 함)이 있으면 partial
        status = "partial" if short or over or missed or notes or s_log.notes or b_log.notes else "done"
        over_text = ", ".join(f"{self._name(c)} {n}주" for c, n in over.items())
        return self._finish(status, base, f"주문 {_orders_text(capped, self.names)}" +
                            (f" · 못 채움 {short}" if short else "") +
                            (f" · 목표보다 더 체결 {over_text} - 계좌를 확인하세요" if over else ""))

    def _cancel_leftovers(self, codes: Set[str]) -> Tuple[bool, str]:
        """재조정 전 대상 종목의 남은 미체결을 취소한다 (대상 밖 종목의 미체결은 건드리지 않는다).

        같은 날 앞선 실행이 주문 라운드 도중(주문 뒤 30초 취소 전) 끝났다가 다시 시작하면 그 실행의 지정가 주문이
        거래소에 남아 있다. 그날 재조정 완료 기록(`last_rebalance`)은 끝에야 남으므로 새 실행이 같은 주문을 다시 내고,
        잔고에는 미체결이 보이지 않아 두 주문이 다 체결되면 두 배가 된다. 대상 종목은 봇이 맞추는 종목이라 직접 낸 주문도
        함께 취소한다 (낙폭 청산 `liquidate` 와 같은 범위).

        Args:
            codes: 대상 종목 코드.

        Returns:
            (취소한 주문이 있는지, 실패 사유). 사유가 빈 문자열이 아니면(미체결 조회 실패·취소 실패) 남은 주문을 모르므로
            호출부는 주문을 내지 않는다. 취소한 주문이 있으면 그 사이 체결된 몫까지 보도록 호출부가 계좌를 다시 읽는다.
        """
        pend = self.broker.pending()
        if pend is None:
            return False, "미체결 조회 실패"
        done: List[Pending] = []
        failed: List[Pending] = []
        for x in pend:
            if x.code in codes:
                (done if self.broker.cancel(x) else failed).append(x)
        if not done and not failed:
            return False, ""
        self._record("leftover_cancel", orders=[asdict(x) for x in done], failed=[asdict(x) for x in failed])
        if done:
            BOT_STATE.add_event("system", f"{self.label} 재조정 전 대상 종목 미체결 {len(done)}건 취소 - 같은 날 앞선 실행이 "
                                "남긴 주문이거나 직접 낸 주문 (새 잔고로 다시 계산): "
                                + ", ".join(f"{self._name(x.code)} {'매수' if x.side == 'BUY' else '매도'} {x.unfilled}주"
                                            for x in done), notify=True)
        return bool(done), "미체결 취소 실패" if failed else ""

    def _weights(self, core: Mapping[str, float], sats: Mapping[str, float], sat_codes: List[str]) -> Dict[str, float]:
        """재조정 비중 = 위험자산 + 현금 ETF(나머지 = 1 − Σ위험자산 − Σ위성, 0 이상) + 호가를 물은 위성.

        Args:
            core: 위험자산 비중 (없는 종목은 0).
            sats: 위성 비중 (없는 위성은 0 - 보유 중인데 목표가 없으면 0 으로 판다).
            sat_codes: 이번 재조정에서 호가를 물은 위성 코드.

        Returns:
            코드 → 비중. 위성이 없으면 예전과 같은 위험자산 + 현금 ETF 만.
        """
        prm = self.params
        weights = {c: core.get(c, 0.0) for c in prm.assets}
        sat_w = {c: sats.get(c, 0.0) for c in sat_codes}
        if prm.cash_code:
            weights[prm.cash_code] = max(0.0, 1 - sum(weights.values()) - sum(sat_w.values()))
        weights.update(sat_w)
        return weights

    def _targets(self, weights: Mapping[str, float], prices: Mapping[str, float], band_prices: Mapping[str, float],
                 skipped: Mapping[str, str], held: Mapping[str, int], budget: float, sat_codes: List[str],
                 base: Optional[Tuple[Mapping[str, float], Mapping[str, int]]] = None
                 ) -> Tuple[Dict[str, int], List[Order]]:
        """비중 → 반올림 목표 주식 수(건너뛴 종목은 보유 그대로) → 재조정 주문 (상한 적용 전).

        위성은 폭 판단(risky)에 들어가고, 0주 ↔ 보유 전환이면 폭과 무관하게 재조정을 일으킨다(always).
        조정 비중이면(base 가 있으면) 기본 비중보다 늘린 종목(위성 포함)의 목표를 max(기본 목표, 내림(조정 비중 × 예산 ÷ 가격),
        min(보유, 반올림)) 이하로 줄인다 - 1주가 큰 종목(예산 100만원에 1주 17.7%)이 반올림으로 기울기 한도를 넘게 새로
        사지는 않되, 이미 들고 있는 주식은 반올림이 지키는 동안 그대로 둔다(1주 ≈ 목표인 위성이 날마다 사고팔리지 않게).
        줄이는 쪽은 반올림 그대로, 기본 비중은 그대로.

        Args:
            weights: 코드 → 비중.
            prices: 호가가 정상인 종목의 중간가.
            band_prices: 폭 판단용 1주 가격 (건너뛴 종목은 평가액 ÷ 보유).
            skipped: 건너뛴 종목 → 사유.
            held: 호가를 물은 종목의 보유 수량.
            budget: 예산(원).
            sat_codes: 호가를 물은 위성 코드.
            base: (기본 비중, 기본 목표 주식 수) - 조정 비중의 목표를 계산할 때만.

        Returns:
            (목표 주식 수, 주문 목록).
        """
        target = target_shares({c: w for c, w in weights.items() if c in prices}, prices, budget)
        if base is not None:
            base_w, base_t = base
            for c, n in target.items():
                if weights[c] > base_w.get(c, 0.0):  # 작은 값은 부동소수점 꼬리(4.9999999)로 1주를 잃지 않게
                    floor_t = int(weights[c] * budget / prices[c] + 1e-9)
                    target[c] = min(n, max(base_t.get(c, 0), floor_t, min(held.get(c, 0), n)))
        for c in skipped:
            target[c] = held[c]
        orders = rebalance_orders(held, band_prices, target, budget, self.params.band,
                                  list(self.params.assets) + sat_codes, always=sat_codes)
        return target, orders

    def _stance_use(self, base_core: Mapping[str, float], *, fully_invested: bool) -> _StanceUse:
        """그 시점의 스탠스로 이번 재조정의 비중을 정한다 - 무엇이 실패해도 예외 없이 기본 비중으로 (설계 §5-3·§9).

        설정 `news_enabled` 가 꺼져 있으면 소스를 부르지 않고 disabled(기본 비중). 보기가 invalid 면 `STANCE_RETRY_SEC` 뒤
        한 번 더 부른다 (스탠스를 쓰는 도중 같은 일시 읽기 실패가 그날 위성 매도로 이어지지 않게 - 그래도 invalid 면 기본 비중).
        적용 중이 아니면 기본 비중(이벤트 없음 - 상태 바뀜은 스탠스 저장소의 poll 이 알린다). 조정 비중이 검사를 못 넘으면
        기본 비중 + 오류 이벤트. 소스·계산·설명 문구에서 예외가 나면 로그·오류 이벤트 후 기본 비중.

        Args:
            base_core: 계획의 기본 비중 (위험자산만).
            fully_invested: 실행하는 계획이 rotation 이면 True - 줄인 몫을 고른 종목에 되돌린다 (`_adjusted`).

        Returns:
            이번 재조정의 스탠스 판단.
        """
        if not self.news_enabled:  # 설정 끔 - 소스를 부르지 않는다 (refresh 와 소스 사이에 설정이 바뀌어도 기울지 않게)
            return _StanceUse(status=DISABLED, reason="", created_at=None, source=None, events=(), g={},
                              core=dict(base_core), sats={}, tilt="", applied=False)
        view: Any = None
        prior: Optional[_StanceUse] = None
        try:
            view = self.stance()  # 호출부(rebalance)가 소스가 있을 때만 부른다
            if view.status == INVALID:
                self.sleep(STANCE_RETRY_SEC)
                view = self.stance()
            stance = view.stance
            prior = _StanceUse(
                status=view.status, reason=view.reason,
                created_at=stance.created_at.isoformat() if stance is not None else None,
                source=stance.source if stance is not None else None,
                events=tuple(e.id for e in stance.events) if stance is not None else (),
                g=dict(view.alloc), core=dict(base_core), sats={}, tilt="", applied=False)
            if not view.active:
                return prior
            core, sats, error = self._adjusted(base_core, view.alloc, fully_invested=fully_invested)
            if error:
                reason = f"비중 검사 실패 - 기본 비중으로 재조정: {error}"
                BOT_STATE.add_event("error", f"뉴스 스탠스 {reason}")
                return dataclasses.replace(prior, reason=reason)
            tilt = describe_tilt(base_core, core, sats, self.names)
            return dataclasses.replace(prior, core=core, sats=sats, tilt=tilt, applied=True)
        except Exception as e:
            return self._stance_failed(prior, base_core, e, view)

    def _stance_failed(self, prior: Optional[_StanceUse], base_core: Mapping[str, float], e: Exception,
                       view: Any = None) -> _StanceUse:
        """스탠스 처리 중 예외 → 로그·오류 이벤트, 기본 비중 판단 (except 블록 안에서 불러 traceback 을 남긴다).

        Args:
            prior: 예외 전에 꺼내 둔 스탠스 정보 (없으면 None - 상태는 보기에서, 그것도 없으면 invalid).
            base_core: 기본 비중.
            e: 난 예외.
            view: 소스가 돌려준 보기 (소스가 예외를 냈으면 None).

        Returns:
            기본 비중을 쓰는 판단 (사유 = 처리 실패 문구).
        """
        reason = f"처리 실패 - 기본 비중으로 재조정: {type(e).__name__}: {e}"
        logger.exception("뉴스 스탠스 %s", reason)
        BOT_STATE.add_event("error", f"뉴스 스탠스 {reason}")
        if prior is not None:
            return dataclasses.replace(prior, reason=reason, core=dict(base_core), sats={}, tilt="", applied=False)
        status = view.status if isinstance(view, StanceView) else INVALID
        return _StanceUse(status=status, reason=reason, created_at=None, source=None, events=(), g={},
                          core=dict(base_core), sats={}, tilt="", applied=False)

    @staticmethod
    def _stance_note(use: _StanceUse, sat_codes: List[str], base_weights: Mapping[str, float],
                     weights: Mapping[str, float], base_orders: List[Order], orders: List[Order]) -> _StanceNote:
        """stance 기록 한 줄(반영 vs 미반영 - 설계 §5-5)·반영 이벤트·결과 news 를 만든다 (부수 효과 없음 - 호출부가 쓴다).

        Args:
            use: 이번 재조정의 스탠스 판단.
            sat_codes: 호가를 물은 위성 (비중 기록에서는 위성을 sats 로 따로 남긴다).
            base_weights: 기본 비중 (위험자산 + 현금 ETF + 위성 0).
            weights: 실제로 쓴 비중.
            base_orders: 기본 비중이었으면 냈을 주문 (상한 적용 전).
            orders: 실제 주문 (상한 적용 전).

        Returns:
            기록 필드·이벤트(적용했을 때만 - 조정이 없으면 알림 없이)·news {status, reason, created_at, tilt}.
        """
        record = {"created_at": use.created_at, "source": use.source, "events": list(use.events), "g": dict(use.g),
                  "base_weights": {c: w for c, w in base_weights.items() if c not in sat_codes},
                  "weights": {c: w for c, w in weights.items() if c not in sat_codes}, "sats": dict(use.sats),
                  "base_orders": [asdict(o) for o in base_orders], "orders": [asdict(o) for o in orders],
                  "status": use.status, "reason": use.reason, "tilt": use.tilt}
        event: Optional[Tuple[str, bool]] = None
        if use.applied:
            n = len(use.events)
            event = ((f"뉴스 스탠스: {NO_TILT} (사건 {n}건)", False) if use.tilt == NO_TILT
                     else (f"뉴스 스탠스 반영: {use.tilt} (사건 {n}건)", True))
        news = {"status": use.status, "reason": use.reason, "created_at": use.created_at, "tilt": use.tilt}
        return _StanceNote(record=record, event=event, news=news)

    def _apply_caps(self, orders: List[Order], quotes: Dict[str, Quote],
                    budget: float) -> Tuple[List[Order], Dict[str, str]]:
        """1회 주문 상한(매수 수량)·총 매매 한도(매도 먼저)를 주문할 호가(매수 = 매도1, 매도 = 매수1)로 적용한다.

        줄인 사유는 notes 로. 매수 상한은 주문 직전(`_place_round`)에 그때 호가로 한 번 더 본다. 나눠 사기(`split_buys` -
        실행하는 계획이 rotation)면 매수 수량을 1회 상한으로 줄이지 않는다 - `_place_round` 가 상한 이하 여러 주문으로 나눠
        그날 낸다. 그때 1주가 상한보다 비싼 매수는 여기서 뺀다 (`_place_round` 와 같은 판단·문구 - dry run 도 실주문이 할 일을
        보이고, 사지 못할 종목이 총 매매 한도를 쓰지 않게). 총 매매 한도는 모드와 무관하게 그대로다.
        """
        lim = self.limits
        split = self.split_buys
        left = budget * lim.max_trade_pct / 100
        out: List[Order] = []
        notes: Dict[str, str] = {}
        for o in orders:
            p = quotes[o.code].ask if o.side == "BUY" else quotes[o.code].bid
            qty = o.qty
            if o.side == "BUY" and split and p > lim.max_order_amount:  # 나눠 사도 1주가 상한보다 비싸면 살 수 없다
                notes[o.code] = f"1주 가격 {p:,}원 > 1회 주문 상한 {lim.max_order_amount:,}원"
                continue
            if o.side == "BUY" and not split and qty * p > lim.max_order_amount:
                qty = int(lim.max_order_amount // p)
                notes[o.code] = f"1회 주문 상한 {lim.max_order_amount:,}원 - {o.qty}주 → {qty}주 (나머지는 다음 날)"
            if qty * p > left:
                qty = max(0, int(left // p))
                notes[o.code] = f"총 매매 한도(예산의 {lim.max_trade_pct:g}%) - {o.qty}주 → {qty}주 (나머지는 다음 날)"
            left -= qty * p
            if qty > 0:
                out.append(Order(o.code, o.side, qty))
        return out, notes

    def _finish(self, status: str, base: Dict[str, Any], text: str) -> Dict[str, Any]:
        """재조정 결과 기록·이벤트·상태 (retry 외에는 그날 재조정을 마친 것으로)."""
        result = {"status": status, "day": self._today(), **base}
        self.state.mark_rebalanced(self._today())
        self._record("result", **result)
        BOT_STATE.update_alloc(last_result=result, last_rebalance=self._today())
        kind = "order" if status in ("done", "partial") else "system"
        extra = {"ok": status == "done"} if kind == "order" else {}
        BOT_STATE.add_event(kind, f"자산배분 재조정 [{status}] {text}", notify=status in ("done", "partial"), **extra)
        return result

    # -- 낙폭 한도 -------------------------------------------------------------

    def check_drawdown(self) -> Optional[bool]:
        """고점 대비 낙폭 점검. 한도면 대상 종목 전량 매도·매수 중지·정지 상태 저장 후 True, 한도 아래면 False.

        계좌 조회 실패는 발동으로 보지 않고 None(모름 - 세션 루프가 `DD_RETRY_SEC` 뒤 다시 점검). 고점이 없으면 지금
        자산을 고점으로. 바뀐 뉴스 설정은 여기서 고점을 조정하며 반영한다 (`_apply_news_setting` - 설정 전환만으로 낙폭이
        뛰어 청산되지 않게).
        """
        acct = self.broker.account()
        if acct is None:
            logger.warning("자산배분 낙폭 점검 - 계좌 조회 실패 (1분 뒤 다시)")
            return None
        self._apply_news_setting(acct)
        eq = self.equity(acct)
        if self.state.peak is None:
            self.state.update_peak(eq, self._today(), self.news_enabled)
        dd = self.state.drawdown(eq) or 0.0
        limit = self.limits.max_drawdown_pct
        BOT_STATE.update_alloc(equity=round(eq), peak=self.state.peak, drawdown=round(dd, 2), dd_limit=limit)
        BOT_STATE.record_equity(acct.total_eval)
        if dd >= limit * DD_WARN_RATIO[1]:
            BOT_STATE.set_alert("alloc_dd", "critical", f"자산배분 낙폭 {dd:.1f}% (한도 {limit:g}%)")
        elif dd >= limit * DD_WARN_RATIO[0]:
            BOT_STATE.set_alert("alloc_dd", "warning", f"자산배분 낙폭 {dd:.1f}% (한도 {limit:g}%)")
        else:
            BOT_STATE.clear_alert("alloc_dd")
        if dd < limit:
            return False
        reason = f"낙폭 {dd:.1f}% ≥ 한도 {limit:g}% (고점 {self.state.peak:,.0f}원 → {eq:,.0f}원)"
        BOT_STATE.add_event("kill_switch", f"자산배분 낙폭 한도 - {reason}. 대상 종목 전량 매도·정지"
                            + (" (dry run - 주문 없음)" if self.limits.dry_run else ""))
        self.broker.halt_buys()
        left = [] if self.limits.dry_run else self.liquidate()
        self.state.halt(reason, self.now().isoformat(timespec="seconds"))
        self._record("halt", reason=reason, left=left, dry_run=self.limits.dry_run)
        if left:
            BOT_STATE.add_event("error", "자산배분 청산 못 한 종목 - 수동 매도 필요: " + ", ".join(left))
        return True

    def liquidate(self) -> List[str]:
        """대상 종목 미체결 취소 → 전량 매도 (재주문 규칙). 못 판 종목 코드를 돌려준다.

        낙폭 한도의 보호 매도라 그동안 정지 요청을 보지 않는다 (`_liquidating` - 예외로 끝나도 되돌린다).
        """
        self._liquidating = True
        try:
            pend = self.broker.pending() or []
            uni = set(self.universe())
            for x in pend:
                if x.code in uni:
                    self.broker.cancel(x)
            acct = self.broker.account()
            if acct is None:
                return sorted(uni)
            goal = {c: 0 for c in uni if acct.qty.get(c, 0) > 0}
            deadline = max(self.now(), datetime.combine(self.now().date(),
                                                        datetime.strptime(EXEC_DEADLINE, "%H:%M").time()))
            log = self._trade("SELL", goal, deadline)
            return sorted(log.left)
        finally:
            self._liquidating = False

    def end_of_day(self) -> None:
        """장 마감 뒤 고점 갱신 (계좌 조회 실패면 건너뜀). 바뀐 뉴스 설정은 고점을 조정하며 먼저 반영한다."""
        acct = self.broker.account()
        if acct is None:
            return
        self._apply_news_setting(acct)
        eq = self.equity(acct)
        self.state.update_peak(eq, self._today(), self.news_enabled)
        BOT_STATE.update_alloc(equity=round(eq), peak=self.state.peak, drawdown=round(self.state.drawdown(eq) or 0, 2))

    def note_outside_holdings(self) -> None:
        """세션 시작 때 대상 밖 보유를 한 번 알린다 (건드리지 않음 - 예산·낙폭에서도 뺀다).

        뉴스가 켜져 있으면 보유 중인 위성도 한 번 알린다 - 대상 종목이라 재조정 때 스탠스 목표로 맞추고, 스탠스가 없거나
        꺼지면 판다 (사용자가 직접 산 같은 종목도 흡수되니 미리 보이게). 세션의 첫 계좌 조회라 봇이 멈춘 사이 바뀐 설정을
        먼저 반영한다 (`_apply_news_setting` - 알림·아침 계획의 위성 이름표가 지금 설정을 따르게).
        """
        acct = self.broker.account()
        if acct is None:
            return
        self._apply_news_setting(acct)
        uni = set(self.universe())
        outside = {c: q for c, q in acct.qty.items() if c not in uni and q > 0}
        if outside:
            BOT_STATE.add_event("system", "자산배분 대상 밖 보유 (건드리지 않음): "
                                + ", ".join(f"{c} {q}주" for c, q in sorted(outside.items())))
        sats = [(c, acct.qty[c]) for c in self._satellites() if acct.qty.get(c, 0) > 0]
        if sats:
            BOT_STATE.add_event("system", "뉴스 위성 보유 - 재조정 때 스탠스 목표로 맞춤 (스탠스가 없거나 꺼지면 매도): "
                                + ", ".join(f"{self._name(c)} {q}주" for c, q in sats))


async def run_alloc_session(runner: AllocRunner, stop_event: asyncio.Event, kill_event: asyncio.Event, *,
                            market_open: Callable[[], bool], now: Callable[[], datetime] = datetime.now,
                            refresh: Optional[Callable[[AllocRunner], None]] = None,
                            on_tick: Optional[Callable[[], None]] = None, tick_sec: float = 2.0) -> str:
    """자산배분 하루 세션 루프 (장중, tick_sec 마다). 블로킹 호출은 모두 to_thread.

    - 시작: 정지 상태(낙폭 한도)면 매매 없이 "drawdown_halt". refresh 로 최신 설정을 넣은 뒤 대상 밖 보유를 한 번 알린다.
    - 계획: 없으면 PLAN_RETRY_SEC 마다 다시 (그날 이미 재조정했어도 화면 표시용으로 만든다).
    - 재조정: 실행 시각 이후·EXEC_DEADLINE 전·그날 안 했으면 한 번 ("retry" - 계좌·미체결 조회 실패, 남은 미체결 취소
      실패 - 면 1분 뒤 다시). 마감 시각이 지나도록 못 했으면 이유를 이벤트로 한 번 (`_missed_rebalance_note` - 늦게 시작·
      실행 시각 동안 루프가 안 돎(PC 멈춤, 외부 알림) = system, 계획·재조정 실패 = error - 재조정은 마지막 retry 사유,
      없으면 계좌 조회 실패). 장 마감 뒤에 깨서 반복문이 곧바로 끝나도 알린다.
    - 낙폭: DD_CHECK_SEC 마다 (계좌 조회 실패면 DD_RETRY_SEC 뒤 다시) - 한도면 "drawdown_halt".
    - 장 마감: 고점 갱신 후 "market_closed". 정지·킬 스위치 신호는 매 회 확인. 날짜가 바뀌었으면(밤새 PC 대기 뒤 다음 날
      장중에 깸) 장 마감과 같이 끝낸다 - 다음 날은 호출부(main.run_bot)가 새 세션·새 계획으로 연다.

    Args:
        runner: 실행기.
        stop_event: 정지 요청.
        kill_event: 수동 킬 스위치 발동 신호 (main.KILL_SWITCH_EVENT).
        market_open: 장중 여부 (블로킹 가능 - main.is_market_open).
        now: 현재 시각 (테스트 시계).
        refresh: 시작 때와 매 회 실행기에 최신 설정을 넣는 콜백 (main 전역 ALLOC_PARAMS·ALLOC_LIMITS·뉴스 설정).
        on_tick: 매 회 부르는 콜백 (네트워크·PC 대기 감지).
        tick_sec: 루프 간격(초).

    Returns:
        "market_closed" | "stopped" | "kill_switch" | "drawdown_halt"
    """
    if runner.state.halted:
        BOT_STATE.add_event("system", f"자산배분 낙폭 한도 정지 상태 ({runner.state.halt_reason}) - 대시보드에서 "
                            "'재개' 하기 전에는 매매하지 않습니다")
        return "drawdown_halt"
    start = now()
    today = start.date().isoformat()
    deadline = datetime.combine(start.date(), datetime.strptime(EXEC_DEADLINE, "%H:%M").time())
    if refresh is not None:  # 첫 계좌 조회(시작 알림) 전에 최신 설정 - 실행기를 만든 뒤(자정 등) 바뀐 설정으로 고점을 두 번 조정하지 않게
        refresh(runner)
    await asyncio.to_thread(runner.note_outside_holdings)
    plan: Optional[Plan] = None
    next_plan = next_dd = next_rebalance = start
    late_noted = False
    in_window = tried = False  # 실행 시각~마감 사이에 루프가 돌았는지 · 재조정을 한 번이라도 불렀는지 (못 한 이유 판단)
    retry_why = ""  # 마지막 retry 사유 (마감까지 못 하면 그 사유로 알린다)

    def note_missed() -> None:
        """재조정을 못 한 채 마감 시각이 지났을 때 이유를 한 번 알린다."""
        kind, message, notify = _missed_rebalance_note(start, runner.limits.exec_time, in_window, tried, retry_why)
        BOT_STATE.add_event(kind, message, notify=notify)

    while await asyncio.to_thread(market_open):
        if kill_event.is_set():
            return "kill_switch"
        if stop_event.is_set():
            return "stopped"
        t = now()
        if t.date() != start.date():  # 밤새 대기 뒤 다음 날 장중에 깸 - 전날 계획·날짜로 잇지 않고 전날 세션을 끝낸다
            break
        if refresh is not None:
            refresh(runner)
        if on_tick is not None:
            on_tick()
        lim = runner.limits
        done = runner.state.last_rebalance == today
        BOT_STATE.update_alloc(exec_time=lim.exec_time, deadline=EXEC_DEADLINE, dry_run=lim.dry_run, done_today=done)
        if plan is None and t >= next_plan:
            plan = await asyncio.to_thread(runner.make_plan)
            if plan is None:
                next_plan = t + timedelta(seconds=PLAN_RETRY_SEC)
        hhmm = t.strftime("%H:%M")
        if not done and not late_noted:
            if hhmm >= EXEC_DEADLINE:
                late_noted = True
                note_missed()
            elif hhmm >= lim.exec_time:
                in_window = True
                if plan is not None and t >= next_rebalance:
                    tried = True
                    res = await asyncio.to_thread(runner.rebalance, plan)
                    if res.get("status") == "retry":
                        next_rebalance = t + timedelta(seconds=REBALANCE_RETRY_SEC)
                        retry_why = str(res.get("reason") or retry_why)
        if t >= next_dd:
            hit = await asyncio.to_thread(runner.check_drawdown)
            if hit:
                return "drawdown_halt"
            next_dd = t + timedelta(seconds=DD_RETRY_SEC if hit is None else DD_CHECK_SEC)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=tick_sec)
            return "stopped"
        except asyncio.TimeoutError:
            pass
    if not late_noted and runner.state.last_rebalance != today and now() >= deadline:
        note_missed()  # 마감 시각 동안 멈춰 있다가 장 마감 뒤·다음 날에 깨면 반복문이 곧바로 끝난다 (§2-35·§2-41)
    await asyncio.to_thread(runner.end_of_day)
    return "market_closed"


def _missed_rebalance_note(start: datetime, exec_time: str, in_window: bool, tried: bool,
                           retry_why: str) -> Tuple[str, str, bool]:
    """재조정을 못 하고 마감 시각이 지난 날의 안내 (이벤트 종류·문구·외부 알림 여부).

    Args:
        start: 세션 시작 시각.
        exec_time: 실행 시각 (HH:MM).
        in_window: 실행 시각~마감 사이에 세션 루프가 한 번이라도 돌았는지.
        tried: 재조정을 한 번이라도 불렀는지.
        retry_why: 마지막 retry 사유 (없으면 빈 문자열).

    Returns:
        (kind, message, notify). 늦게 시작·PC 멈춤은 봇 오류가 아니라 system (보고서가 error 를 '봇 오류 정지'로 센다) -
        멈춤은 화면을 보지 못한 사이라 외부 알림으로도 보낸다. 계획·재조정 실패는 error.
    """
    if start.strftime("%H:%M") >= EXEC_DEADLINE:
        return ("system", f"자산배분 재조정 시각({exec_time})이 지나 시작해 오늘은 재조정하지 않습니다 (내일 다시)", False)
    if not in_window:
        return ("system", f"자산배분 재조정 시각({exec_time}~{EXEC_DEADLINE})에 프로그램이 멈춰 있어 재조정하지 못했습니다 "
                "(PC 대기·절전 의심) - 다음 거래일에 맞춥니다", True)
    if not tried:  # 실행 시각 동안 계획이 없었다 (마감 시각에 만들어졌어도 재조정은 부르지 않았다)
        return ("error", "자산배분 계획을 만들지 못해 오늘 재조정하지 않습니다 (일봉 조회·검사 실패 - 이벤트 확인)", False)
    return ("error", f"자산배분 재조정을 마치지 못했습니다 ({retry_why or '계좌 조회 실패'} 반복) - 내일 다시 맞춥니다", False)


def _order_key(no: str) -> str:
    """주문번호 비교용 (앞자리 0·공백 무시 - 주문 응답과 미체결 조회의 표기가 다를 수 있다)."""
    return str(no).strip().lstrip("0")


def _moved(code: str, before: Account, acct: Optional[Account], side: str) -> bool:
    """라운드 전보다 잔고가 주문 방향으로 움직였는지 (계좌 조회 실패면 False - 모름. 반대 방향 변화는 체결이 아니다)."""
    if acct is None:
        return False
    d = acct.qty.get(code, 0) - before.qty.get(code, 0)
    return d > 0 if side == "BUY" else d < 0


def _orders_text(orders: List[Order], names: Dict[str, str]) -> str:
    """주문 목록 한 줄 요약."""
    return ", ".join(f"{'매도' if o.side == 'SELL' else '매수'} {names.get(o.code, o.code)} {o.qty}주" for o in orders) \
        or "없음"


class KisAllocBroker:
    """KIS 계좌·시세·주문 (data_fetcher 조회, OrderExecutor 주문 - 모든 호출은 kis_auth._url_fetch 경유)."""

    def __init__(self, env_dv: str, executor: Any, reason: str = "자산배분 재조정") -> None:
        """
        Args:
            env_dv: KIS 환경 ("real"/"demo" 등).
            executor: 계좌 공용 OrderExecutor (킬 스위치와 같은 객체 - halt_buys 공유).
            reason: 주문 신호 사유 (로그·주문 기록에 남는다 - 오버나잇은 "오버나잇").
        """
        self.env_dv = env_dv
        self.executor = executor
        self.reason = reason

    def daily_closes(self, code: str, start: str, end: str) -> Optional[Tuple[str, pd.Series]]:
        """기간 일봉 종가 (수정주가). 실패·빈 결과는 None."""
        got = data_fetcher.get_daily_range(code, start, end, self.env_dv)
        if got is None or got[1].empty:
            return None
        name, df = got
        return name, pd.Series(df["close"].astype(float).values, index=pd.to_datetime(df["date"], format="%Y%m%d"))

    def account(self) -> Optional[Account]:
        """보유(새 조회) + 같은 잔고 응답의 총평가금액. 둘 중 하나라도 실패면 None."""
        h = data_fetcher.get_holdings_checked(self.env_dv, fresh=True)
        if h is None:
            return None
        d = data_fetcher.get_deposit(self.env_dv)
        if not d or not d.get("total_eval"):
            return None
        qty = {str(r.stock_code): int(r.quantity) for r in h.itertuples()} if not h.empty else {}
        value = {str(r.stock_code): int(r.eval_amount) for r in h.itertuples()} if not h.empty else {}
        avg = ({str(r.stock_code): float(r.avg_price) for r in h.itertuples()}
               if not h.empty and "avg_price" in h.columns else {})
        return Account(qty=qty, value=value, total_eval=int(d["total_eval"]), avg=avg)

    def quote(self, code: str) -> Optional[Quote]:
        """최우선 호가 (매수1·매도1 중 하나라도 0 이면 None)."""
        ob = data_fetcher.get_orderbook(code, self.env_dv)
        bid = (ob.get("bid_prices") or [0])[0] if ob else 0
        ask = (ob.get("ask_prices") or [0])[0] if ob else 0
        if not (bid > 0 and ask > 0):
            return None
        return Quote(bid=int(bid), ask=int(ask), price=int(ob.get("current_price") or (bid + ask) // 2))

    def buyable(self, code: str, price: int) -> int:
        """매수가능금액(원, 미수 없음). 실패 0."""
        return int(data_fetcher.get_buyable_amount(code, price, self.env_dv).get("amount", 0))

    def buyable_checked(self, code: str, price: int) -> Optional[int]:
        """매수가능금액(원, 미수 없음). 실패 None (0원과 구분 - 오버나잇은 다시 시도한다)."""
        got = data_fetcher.get_buyable_amount_checked(code, price, self.env_dv)
        return None if got is None else int(got.get("amount", 0))

    def place(self, code: str, side: str, qty: int, price: int, name: str) -> Placed:
        """지정가 주문 (strength 0.5 + target_price → 실행기 지정가, 매도는 잔고 확인 없이 - 수량은 호출부가 확인)."""
        sig = Signal(stock_code=code, stock_name=name, action=Action.BUY if side == "BUY" else Action.SELL,
                     strength=0.5, reason=self.reason, target_price=price, quantity=qty)
        res = self.executor.execute_signal(sig, verify_holding=False)
        if not res.empty:
            row = res.iloc[0]
            return Placed(ok=True, uncertain=False, order_no=str(row.get("ODNO", "") or ""), error="")
        flag = res.attrs.get("uncertain")
        code_ = str(res.attrs.get("error_code") or "")
        uncertain = bool(flag) if flag is not None else code_ in ("", "0")
        return Placed(ok=False, uncertain=uncertain, order_no="",
                      error=f"[{code_}] {res.attrs.get('error_msg') or ''}".strip())

    def pending(self) -> Optional[List[Pending]]:
        """오늘 미체결 (조회 실패 None)."""
        df, ok = data_fetcher.get_pending_orders(self.env_dv)
        if not ok:
            return None
        if df.empty:
            return []
        return [Pending(order_no=str(r.get("order_no", "")), org_no=str(r.get("org_no", "")),
                        code=str(r.get("stock_code", "")), side="BUY" if "매수" in str(r.get("order_type", "")) else "SELL",
                        unfilled=int(r.get("unfilled_qty", 0) or 0)) for r in df.to_dict("records")]

    def cancel(self, p: Pending) -> bool:
        """미체결 잔량 전부 취소."""
        return bool(data_fetcher.cancel_order(p.order_no, p.code, p.unfilled, p.org_no, self.env_dv).get("success"))

    def halt_buys(self) -> None:
        """실행기 매수 거부 (킬 스위치와 같은 장치)."""
        self.executor.halt_buys = True
