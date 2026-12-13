"""
main.py - 실시간 시그널 기반 자동매매 실행 루프

동작 개요:
    1. KIS 인증(ka.auth) 후 장 시작(09:00) 전이면 대기하고, 장중(09:00~15:30)에는
       관심종목의 현재가를 websocket_manager(REST 호가 폴링)로 구독한다.
    2. 가격이 갱신될 때마다 (워커 스레드에서):
       a) 킬 스위치(계좌 손실률 -3% 이상)를 먼저 점검한다. 발동 시 보유 종목 전량
          시장가 매도 후 프로그램을 종료한다.
       b) generate_signal()로 RSI(14) <= 30 매수 시그널을 판단한다.
    3. BUY 시그널이 발생하면 1주 매수 주문을 order_executor.OrderExecutor로 실행한다.
    4. 주문/킬스위치 결과는 로그(logs/<env>/)와 대시보드 이벤트로 남긴다.
    5. 장 마감(15:30), 킬 스위치 발동, 또는 Ctrl+C 시 구독 해제 후 안전하게 종료한다.

사전 준비:
    - config/kis_devlp.yaml 에 앱키/계좌 정보가 있어야 한다 (kis_auth.py 참고).
    - 환경변수 KIS_ENV 로 real/demo 를 선택한다 (기본 demo).

주의:
    - websocket_manager.py는 진짜 체결 웹소켓이 아니라 REST 호가 API를 1초마다
      폴링한다. "실시간 현재가"는 이 폴링으로 갱신되는 값이다.
    - 공휴일은 KIS 휴장일 API(실전 전용)로 확인하고, 실패 시 평일 여부로만 판단한다.
"""

import asyncio
import dataclasses
import json
import logging
import math
import os
import sys
import threading
import time
from datetime import date, datetime, time as dtime
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

import pandas as pd
from dotenv import load_dotenv

import kis_auth as ka
from strategy_builder.core import data_fetcher, indicators, kis_tr
from strategy_builder.envutil import env_bool, env_float, env_int
from strategy_builder.core.order_executor import OrderExecutor as OrderExecutor  # 대시보드가 bot.OrderExecutor 로 쓴다
from strategy_builder.core.signal import Action, Signal
from strategy_builder.core.websocket_manager import get_ws_manager
from strategy_builder.review import TradeReviewer, build_trade_context, create_reviewer
from strategy_builder.review.context import MarketExtrasCache
from strategy_builder.review.log import DecisionLogger
from strategy_builder.runtime import BOT_STATE, notify, profile
from strategy_builder.runtime import alloc_runner, news_stance, overnight, session_watch, universe
from strategy_builder.runtime.alloc_state import AllocState
from strategy_builder.runtime.fills_report import close_summary_text, record_fills
from strategy_builder.runtime.keep_awake import keep_awake, power_status
from strategy_builder.runtime.log_analysis import analyze, write_report
from strategy_builder.runtime.news_stance import StanceView
from strategy_builder.runtime.positions_store import PositionStore
from strategy_builder.runtime.presets import shadow_variants
from strategy_builder.runtime.logfiles import (
    DailyJsonlWriter,
    asyncio_exception_handler,
    compress_old_files,
    data_retention_days,
    resolve_log_dir,
    setup_file_logging,
)
from strategy_builder.strategies import AllocLimits, AllocParams, ScalpEngine, ScalpParams, ShadowBook
from strategy_builder.strategies.market_stance import GRADES, MarketStance, applies_to
from strategy_builder.strategies.news import NewsLimits
from strategy_builder.strategies.scalper import (
    Position,
    ScalpDecision,
    Trade,
    position_from_dict,
    position_to_dict,
)

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("main")


# =============================================================================
# 설정
# =============================================================================

ENV_DV = os.environ.get("KIS_ENV", "demo").strip().lower()  # "real"(실전) / "demo"(모의)

# 관심종목: {종목코드: 종목명}
WATCHLIST: Dict[str, str] = {
    "069500": "KODEX 200",
}

MARKET_OPEN = dtime(9, 0)
MARKET_CLOSE = dtime(15, 30)
# 장 시작 뒤 세션(워밍업·시세 조회)을 열기까지 기다리는 초. 장 시작 직후 20~40초는 KIS 현재가·1분봉·일봉 시가가
# 전일 값으로 남아 있을 수 있어(2026-10-12 실측), 그때 시가를 잡으면 1단계 일간 국면이 종일 켜진다
OPEN_SETTLE_SEC = 60

# 매매 전략: "scalp" (초단타 - 1초 틱으로 진입·청산) / "swing_rsi" (일봉 RSI 과매도 1주 매수, 청산 없음)
STRATEGY = os.environ.get("STRATEGY", "scalp").strip().lower()
SCALP_PARAMS = ScalpParams()  # 대시보드 설정(BotSettings.apply)이 교체
SCALP_REGIME_TTL_SEC = 300  # 초단타: 시장 국면 검토(검토기) 결과 재사용 시간
SCALP_REGIME_RETRY_SEC = 30  # 초단타: 일봉 조회 실패로 국면 검토를 못 했을 때 다시 볼 때까지 (거절처럼 TTL 동안 막지 않음)
# 스테이지 1 시장 기준 종목: 이 종목 엔진의 하락 국면을 모든 종목 진입 판단에 넣는다 (관심종목에 없으면 종목 자체만)
REGIME_REF = "069500"
SCALP_RECONCILE_SEC = 30  # 초단타: 엔진 추적 수량 ↔ 잔고 대조 주기 (매수 직후에도 이만큼은 대조하지 않음)
ORDER_VERIFY_DELAY_SEC = 1.0  # 주문 실패 응답 뒤 잔고로 실제 체결 여부를 확인하기 전 대기
# 결과가 불확실한 주문(응답 없음): 확정될 때까지 그 종목을 '주문 중'으로 묶고 틱 시각 기준으로 다시 확인한다
UNRESOLVED_CHECK_SEC = 5  # 잔고로 다시 확인하는 간격
UNRESOLVED_SETTLE_SEC = 10  # 잔고가 그대로여도 이만큼 지나야(두 번 이상 확인) 미체결 조회로 '체결 안 됨' 확정
UNRESOLVED_ALERT_SEC = 120  # 이보다 오래 결과를 모르면 오류 이벤트·경고 칩 (한 번)
HOLDINGS_SYNC_RETRY_SEC = 2.0  # 세션 시작 잔고 대조 재시도 간격 (3번까지, 그래도 실패면 종목별로 틱에서 다시)
HOLDINGS_SYNC_TICK_SEC = 10  # 시작 대조가 실패한 종목이 틱에서 다시 대조하는 간격 (그 전에는 신규 매수 보류)
KILL_SELL_RETRY_SEC = 1.0  # 킬 스위치: 잔고 조회·종목별 매도 재시도 간격 (각 3번까지)
BUY_BLOCK_NOTE_SEC = 600  # 주문 전 확인에서 막힌 매수 신호를 같은 사유로 다시 알리기까지의 간격 (이벤트·로그 폭주 방지)
# 계좌 조건 때문에 이 종목 신규 매수가 거부되는 KIS 오류 코드 → 안내 문구. 재시도해도 같은 거부라 세션 동안 매수를 멈춘다
# (매도는 계속). APBK1622: 인버스·레버리지 등 파생형 ETF 가 계좌의 투자자정보(적정성)와 맞지 않음
BUY_REJECT_CODES = {
    "APBK1622": "투자자정보(적정성) 재등록 필요 - 한국투자 앱·HTS·홈페이지에서 등록",
}
RECORD_TICKS = env_bool("RECORD_TICKS", True)  # logs/ticks-날짜.jsonl 기록 (재생 백테스트용)
# 이 일수보다 오래된 틱 파일은 세션 시작 때 gzip 으로 줄인다 (지우지 않음 - 실전 9종목 하루 10~15MB)
TICK_COMPRESS_DAYS = env_int("TICK_COMPRESS_DAYS", 7, 1, 3650)
# 섀도(가상) 매매: 현재 설정·프리셋별 엔진을 같은 틱으로 돌려 logs/shadow-날짜.jsonl 에 가상 청산 기록 (주문 없음)
SHADOW_ENABLED = True
# 하루 손실 한도(원, 0 = 끔): 오늘 초단타 실현손익 합이 -이 값 이하면 그날 신규·추가 매수 중지 (매도는 계속)
DAILY_LOSS_LIMIT = 0
# 호가 폴링 주기(초). 종목당 이 주기로 1회 조회 - 모의(초당 약 2건 간격)는 종목이 많으면 늘린다
POLL_INTERVAL_SEC = env_float("POLL_INTERVAL_SEC", 1.0, 0.2, 10.0)
INFLIGHT_WAIT_SEC = 30  # 세션 종료 시 처리 중인 틱(주문·체결 확인)이 끝나기를 기다리는 최대 시간
SESSION_RETRY_SEC = (300, 600, 1800)  # 서비스 모드에서 세션 오류 후 재시도 대기 (연속 실패마다 늘림)
# 봇 시작 때 토큰 발급이 일시 장애(인터넷 끊김·KIS 5xx·발급 1분 1회 제한)로 실패하면 이 간격·횟수로 다시 시도
# (2026-10-19 09:12 DNS 실패 한 번으로 "앱키/시크릿 확인" 문구를 내고 멈춰 장 초반 6분을 놓쳤다)
AUTH_START_RETRY_SEC = 60
AUTH_START_RETRIES = env_int("KIS_AUTH_START_RETRIES", 10, 0, 100)
TRADING_DAY_RETRY_SEC = 1800  # 휴장일 조회 실패 시 '개장'으로 간주하고 이만큼 뒤 다시 조회

# 동일 종목 연속 매수 방지용 최소 간격(초) - 시그널이 계속 참이어도 스팸 주문 방지 (swing_rsi)
MIN_ORDER_INTERVAL_SEC = 60

# 매수 한도 - RSI 가 계속 과매도여도 무한 매수하지 않도록 제한
MAX_BUYS_PER_STOCK_PER_DAY = 3  # 종목당 하루 최대 매수 주문 횟수
MAX_POSITION_PCT = 20.0  # 종목당 최대 비중 (총평가금액 대비 %, 기존 보유분 포함)

# RSI 매수 조건
RSI_PERIOD = 14
RSI_BUY_THRESHOLD = 30

# 일봉 데이터 캐시 유효시간(초) - 매 틱마다 API를 호출하지 않도록 함
DAILY_CACHE_TTL_SEC = 300
DAILY_LOOKBACK_DAYS = 100

# 킬 스위치: 계좌 총평가금액이 기준(baseline) 대비 이 비율 이하로 하락하면 발동
KILL_SWITCH_LOSS_RATE = -0.03  # -3%
KILL_SWITCH_CHECK_INTERVAL_SEC = 10  # 잔고 API 호출 간격 (data_fetcher 캐시 TTL과 동일)

# AI 검토기 (TRADE_REVIEWER=off|local, 자세한 설정은 strategy_builder/review/reviewers.py)
REVIEW_COOLDOWN_SEC = env_int("REVIEW_COOLDOWN_SEC", 300, 0, 86400)  # 거절 후 같은 종목 재검토 대기
REVIEW_LOG_PATH = os.environ.get("REVIEW_LOG_PATH") or str(resolve_log_dir() / "review_decisions.jsonl")

# 1회 주문 금액 상한(원, 0=제한 없음). 실전 기본 10만원 - 설정 실수로 큰 주문이 나가는 것을 막는 최종 안전장치
MAX_ORDER_AMOUNT = profile.max_order_amount(profile.normalize(ENV_DV))

# 자산배분(STRATEGY=alloc) 파라미터·한도 - BotSettings.apply() 가 교체 (strategies/allocation.py)
ALLOC_PARAMS = AllocParams()
ALLOC_LIMITS = AllocLimits()
ALLOC_TICK_SEC = 2.0  # 자산배분 세션 루프 간격 (정지·킬 스위치·실행 시각 확인)

# 오버나잇(초단타 세션 안 - runtime/overnight.py) 켜짐·한도 - BotSettings.apply() 가 교체. 켜짐·종목은 세션 시작 때 읽는다
OVERNIGHT_ENABLED = False
OVERNIGHT_LIMITS = overnight.OvernightLimits()

# 뉴스 스탠스(strategies/news.py) 적용 여부·한도 - BotSettings.apply() 가 교체. 끄면 스탠스 파일을 읽지 않는다
NEWS_ENABLED = True
NEWS_LIMITS = NewsLimits()
# 자산배분 세션 루프가 마지막으로 확인한 뉴스 스탠스 보기 (`_poll_news` 가 NEWS_POLL_SEC 마다 갱신 - 상태 바뀜 이벤트용.
# 비중은 실행기가 15:10 재조정 때 직접 읽고, 초단타는 뉴스를 쓰지 않는다 - 2026-10-29)
_news_view: StanceView = StanceView("none")
NEWS_POLL_SEC = 60
_news_next_poll: Optional[float] = None  # 다음 확인 시각 (time.monotonic, None = 아직 확인 안 함)

# 짝 종목 {코드: 짝코드} (정방향 ↔ 인버스). 짝 중 한쪽을 보유·주문 중이면 다른 쪽은 사지 않는다.
# BotSettings.apply() 가 설정(명시 짝 + 알려진 인버스 짝)으로 채운다.
PAIRS: Dict[str, str] = {}
# 운영 중인 세션의 종목별 클라이언트 (짝 확인용, run_session 이 채우고 비운다)
_active_clients: Dict[str, "SignalClient"] = {}
# 봇 포지션 저장소 (run_session 이 연다 - 재시작 뒤 이어 가기, None 이면 저장 안 함: 단위 테스트·세션 밖)
_position_store: Optional[PositionStore] = None
# (날짜, 그날 앞 세션들의 초단타 실현손익 합) - 하루 손실 한도가 재시작해도 0 부터 다시 세지 않게
_pnl_carry: Tuple[Optional[str], float] = (None, 0.0)


def _poll_news(force: bool = False) -> StanceView:
    """뉴스 스탠스를 NEWS_POLL_SEC(60초)에 한 번 확인해 `_news_view` 를 바꾸고 돌려준다 (그 사이엔 직전 보기 그대로).

    `news_stance.NEWS.poll` 이 상태가 바뀌면 이벤트를 낸다(새 버전·형식 오류·오래됨 등). 확인 중 어떤 예외든 로그를 남기고
    invalid(중립) 보기로 바꾼다 - 세션 루프·주문 경로를 깨지 않는다. 파일 확인(stat, 바뀌었을 때만 읽기)이라 가볍다.

    Args:
        force: True 면 간격과 무관하게 지금 확인한다 (세션 시작 등).

    Returns:
        지금 보기.
    """
    global _news_view, _news_next_poll
    now = time.monotonic()
    if not force and _news_next_poll is not None and now < _news_next_poll:
        return _news_view
    _news_next_poll = now + NEWS_POLL_SEC
    try:
        _news_view = news_stance.NEWS.poll(NEWS_ENABLED)
    except Exception as e:
        logger.exception("뉴스 스탠스 확인 실패 - 중립으로 동작")
        _news_view = StanceView(news_stance.INVALID, reason=str(e))
    return _news_view


def cap_order_qty(qty: int, price: float) -> int:
    """주문 금액 상한에 맞춰 수량을 줄인다 (1주도 안 되면 0)

    실전 안전장치: 설정 저장 시에 이어 주문 직전 두 번째 검사다(초단타·스윙 모두).
    `MAX_ORDER_AMOUNT` 는 매 호출 전역을 읽으므로 대시보드 변경이 즉시 반영된다.

    Args:
        qty: 원래 주문 수량.
        price: 1주 기준 가격 (초단타 매수는 현재가와 매도1 중 큰 값).

    Returns:
        상한 이내로 줄인 수량. 상한 0(무제한)·가격 0 이하면 qty 그대로.
    """
    if not MAX_ORDER_AMOUNT or price <= 0:
        return qty
    return min(qty, int(MAX_ORDER_AMOUNT // price))


def _uncertain(result: pd.DataFrame) -> bool:
    """실행기의 실패 결과가 접수됐을 수 있는지 (``attrs["uncertain"]``).

    표시가 없으면 KIS 오류 코드가 있으면(거부 응답 = 처리 안 됨) False, 코드가 없거나 "0"(네트워크)이면 True -
    모르면 접수됐을 수 있다고 보는 쪽이 안전하다.
    """
    flag = result.attrs.get("uncertain")
    if flag is not None:
        return bool(flag)
    return str(result.attrs.get("error_code") or "") in ("", "0")


def _filled_qty(is_buy: bool, base: Optional[int], now: Optional[int], qty: int) -> Optional[int]:
    """주문 전 보유(base)와 지금 보유(now)로 본 체결 수량 (0 ~ qty). 둘 중 하나라도 모르면 None.

    매수는 늘어난 만큼, 매도는 줄어든 만큼. 반대 방향 변화(다른 주문·수동 매매)는 0 으로 본다.
    """
    if base is None or now is None:
        return None
    moved = now - base if is_buy else base - now
    return max(0, min(moved, qty))


@dataclasses.dataclass
class UnresolvedOrder:
    """응답이 불확실한 주문 (타임아웃·연결 끊김). 잔고·미체결로 확정할 때까지 엔진 `pending` 을 그대로 둔다.

    Attributes:
        decision: 주문한 엔진 결정.
        kind: 엔진 pending 종류 ("BUY"/"ADD"/"SELL").
        pre_qty: 주문 전 계좌 보유 (확인 기준, 매도는 마지막으로 확인한 수량. 모르면 None).
        price: 결정 시 현재가 (체결로 확정되면 이 가격으로 기록).
        ts: 결정 틱 시각(epoch 초).
        next_check: 다음 잔고 확인 틱 시각.
        no_change: 잔고가 그대로였던 확인 횟수.
        alerted: 오래 모름 경고를 이미 남겼는지.
    """

    decision: ScalpDecision
    kind: str
    pre_qty: Optional[int]
    price: int
    ts: float
    next_check: float
    no_change: int = 0
    alerted: bool = False

    def to_dict(self) -> Dict[str, Any]:
        """저장 파일용 (다음 세션 시작 때 잔고로 확정)."""
        return {"side": self.decision.action, "kind": self.kind, "qty": self.decision.qty, "price": self.price,
                "ts": self.ts, "pre_qty": self.pre_qty, "reason": self.decision.reason}


def _pnl_carry_today() -> float:
    """오늘 앞 세션들의 초단타 실현손익 합 (날짜가 다르면 0)."""
    day, value = _pnl_carry
    return value if day == date.today().isoformat() else 0.0


def _save_pnl_today() -> None:
    """오늘 실현손익 합(앞 세션 + 이 세션 모든 종목 엔진)을 저장 파일에 남긴다 (재시작해도 하루 손실 한도가 이어지게)."""
    store = _position_store
    if store is None:
        return
    engines = {id(c.scalper): c.scalper for c in list(_active_clients.values()) if c.scalper is not None}
    store.set_pnl_today(_pnl_carry_today() + sum(e.realized_pnl_today() for e in engines.values()))


_market_extras = MarketExtrasCache(data_fetcher.get_news_titles, data_fetcher.get_investor_flows, ttl_sec=600)

# 프로그램 전역 종료 신호 (킬 스위치 발동 시 set). 워커 스레드에서는 call_soon_threadsafe 로 set 한다.
KILL_SWITCH_EVENT = asyncio.Event()
_main_loop: Optional[asyncio.AbstractEventLoop] = None


def _svr_for_env(env_dv: str) -> str:
    """env_dv(real/demo/prod/vps) → kis_auth svr(prod/vps)

    Args:
        env_dv: 환경 구분 (판별은 `data_fetcher.is_real_env`).

    Returns:
        실전이면 "prod", 그 외 "vps".
    """
    return "prod" if data_fetcher.is_real_env(env_dv) else "vps"


# =============================================================================
# 장 시간 판단
# =============================================================================

_trading_day_cache: Dict[date, Tuple[bool, Optional[float]]] = {}  # (개장 여부, 만료 monotonic 또는 None=하루)


def is_trading_day(today: Optional[date] = None) -> bool:
    """
    거래일 여부. 주말은 즉시 False, 평일은 KIS 휴장일 API로 확인(하루 1회 캐시).
    API 조회가 불가능하면(모의투자 미지원 등) 평일이면 True 로 간주한다.

    조회 실패는 TRADING_DAY_RETRY_SEC 동안만 캐시하고 다시 조회한다. 블로킹 KIS 호출을 할 수 있으므로
    이벤트 루프에서는 `asyncio.to_thread` 로 부른다.

    Args:
        today: 판단할 날짜 (기본 오늘).

    Returns:
        개장일이면 True.
    """
    today = today or date.today()
    if today.weekday() >= 5:  # 토(5), 일(6)
        return False

    cached = _trading_day_cache.get(today)
    if cached is not None and (cached[1] is None or time.monotonic() < cached[1]):
        return cached[0]

    result = data_fetcher.get_is_trading_day(today.strftime("%Y%m%d"), ENV_DV)
    is_open = True if result is None else result
    # 조회 실패는 잠시만 기억하고 다시 조회한다 (예전엔 하루 종일 '개장'으로 고정)
    _trading_day_cache[today] = (is_open, time.monotonic() + TRADING_DAY_RETRY_SEC if result is None else None)
    if result is None:
        logger.info("휴장일 조회 불가 - 평일 기준으로 개장 간주 (%d분 뒤 다시 조회)", TRADING_DAY_RETRY_SEC // 60)
    elif not is_open:
        logger.info("오늘(%s)은 휴장일입니다", today)
    return is_open


def is_market_open(now: Optional[datetime] = None) -> bool:
    """거래일 09:00~15:30 여부

    `is_trading_day` 를 거치므로 블로킹 호출이 있을 수 있다(이벤트 루프에서는 to_thread).

    Args:
        now: 판단 시각 (기본 현재).

    Returns:
        장중이면 True.
    """
    now = now or datetime.now()
    if not is_trading_day(now.date()):
        return False
    return MARKET_OPEN <= now.time() <= MARKET_CLOSE


# =============================================================================
# 일봉 데이터 캐시 (RSI 계산용 - 매 틱마다 API 호출하지 않도록 방지)
# =============================================================================

# 1초 틱 기록기 (run_session 이 설정)
_tick_writer: Optional[DailyJsonlWriter] = None
# 섀도(가상) 청산 기록기 (run_session 이 설정)
_shadow_writer: Optional[DailyJsonlWriter] = None
# 하루 손실 한도 경고를 이미 남긴 날짜 (종목 스레드마다 반복 경고하지 않게)
_loss_limit_day: Optional[date] = None
_loss_limit_lock = threading.Lock()


def record_tick(code: str, price: int, orderbook: Optional[Dict[str, Any]]) -> None:
    """틱 1건을 logs/ticks-날짜.jsonl 에 기록 (재생 백테스트 입력).

    워커 스레드에서 불린다. 기록기가 없으면(RECORD_TICKS 끔·세션 밖) 아무것도 안 하고,
    파일 쓰기 실패는 로그만 남긴다(매매를 막지 않음).

    Args:
        code: 종목코드.
        price: 현재가.
        orderbook: 폴링 payload 의 data dict (매수1·매도1·총잔량). None 이면 호가 필드는 None.
    """
    if _tick_writer is None:
        return
    ob = orderbook or {}
    bids, asks = ob.get("bid_prices") or [None], ob.get("ask_prices") or [None]
    row = {
        "ts": datetime.now().isoformat(timespec="milliseconds"), "code": code, "price": price,
        "bid1": bids[0], "ask1": asks[0],
        "bid_vol": ob.get("total_bid_volume"), "ask_vol": ob.get("total_ask_volume"),
    }
    try:
        _tick_writer.write_line(json.dumps(row))
    except OSError as e:
        logger.error("틱 기록 실패: %s", e)


def record_shadow(code: str, name: str, variant: str, trade: Trade) -> None:
    """가상 청산 1건을 logs/shadow-날짜.jsonl 에 기록 (섀도 비교 집계 `shadow_report` 의 입력).

    워커 스레드에서 불린다. 기록기가 없으면 아무것도 안 하고, 파일 쓰기 실패는 로그만 남긴다.

    Args:
        code: 종목코드.
        name: 종목명.
        variant: 변형 이름 (현재 설정 "current" 또는 프리셋 key).
        trade: 가상 청산 기록.
    """
    if _shadow_writer is None:
        return
    row = {
        "ts": datetime.now().isoformat(timespec="seconds"), "code": code, "name": name, "variant": variant,
        "entry_ts": datetime.fromtimestamp(trade.entry_ts).isoformat(timespec="seconds"),
        "exit_ts": datetime.fromtimestamp(trade.exit_ts).isoformat(timespec="seconds"),
        "qty": trade.qty, "entry": round(trade.entry, 2), "exit": trade.exit, "reason": trade.reason,
        "net_pct": trade.net_pct, "pnl": trade.pnl, "mfe_pct": trade.mfe_pct, "mae_pct": trade.mae_pct,
    }
    try:
        _shadow_writer.write_line(json.dumps(row, ensure_ascii=False))
    except OSError as e:
        logger.error("섀도 매매 기록 실패: %s", e)


_daily_cache: Dict[str, dict] = {}
_daily_cache_lock = threading.Lock()


def _get_cached_daily_prices(stock_code: str, days: int = DAILY_LOOKBACK_DAYS) -> pd.DataFrame:
    """일봉 데이터를 캐시하여 반환 (TTL: DAILY_CACHE_TTL_SEC)

    여러 틱 스레드가 부르므로 캐시는 잠금으로 보호하고, 조회(블로킹 KIS)는 잠금 밖에서 한다.

    Args:
        stock_code: 종목코드.
        days: 봉 개수 (API 최대 100봉이라 100 이하).

    Returns:
        일봉 DataFrame. 실패하면 빈 DataFrame (캐시하지 않아 다음 틱에 재시도).
    """
    now_ts = time.monotonic()
    with _daily_cache_lock:
        cached = _daily_cache.get(stock_code)
        if cached and (now_ts - cached["timestamp"]) < DAILY_CACHE_TTL_SEC:
            return cached["df"]

    df = data_fetcher.get_daily_prices(stock_code, days=days, env_dv=ENV_DV)
    if not df.empty:  # 실패(빈 DF)는 캐시하지 않아 다음 틱에 재시도
        with _daily_cache_lock:
            _daily_cache[stock_code] = {"df": df, "timestamp": now_ts}
    return df


# =============================================================================
# 매매 시그널 판단 (RSI 기반)
# =============================================================================

def build_live_daily_df(df: pd.DataFrame, current_price: int, today_str: str) -> pd.DataFrame:
    """일봉 DataFrame 의 마지막 봉을 실시간 현재가로 갱신(또는 당일 봉 추가)한 사본 반환

    Args:
        df: 일봉 (date/open/high/low/close/volume, 비어 있지 않아야 함). 수정하지 않는다.
        current_price: 실시간 현재가.
        today_str: 오늘 날짜 "YYYYMMDD".

    Returns:
        마지막 봉이 오늘이면 종가만 바꾸고, 아니면 OHLC=현재가·거래량 0 인 당일 봉을 붙인 사본.
    """
    live_df = df.copy()
    if str(live_df.iloc[-1]["date"]) == today_str:
        live_df.loc[live_df.index[-1], "close"] = current_price
    else:
        new_row = live_df.iloc[-1].copy()
        new_row["date"] = today_str
        new_row["open"] = current_price
        new_row["high"] = current_price
        new_row["low"] = current_price
        new_row["close"] = current_price
        new_row["volume"] = 0
        live_df = pd.concat([live_df, new_row.to_frame().T], ignore_index=True)
        for col in ("open", "high", "low", "close", "volume"):
            live_df[col] = pd.to_numeric(live_df[col], errors="coerce")
    return live_df


def generate_signal(stock_code: str, stock_name: str, current_price: int) -> Optional[Signal]:
    """
    RSI(14) <= 30 이면 1주 매수 시그널을 생성한다.

    - 일봉 데이터(data_fetcher.get_daily_prices)는 캐시해서 사용하고,
    - 당일 실시간 현재가를 마지막 봉의 종가에 반영해 "라이브 RSI"를 계산한다.

    swing_rsi 전략 전용. 워커 스레드에서 불리며 일봉 캐시 만료 시 블로킹 KIS 조회를 한다.

    Args:
        stock_code: 종목코드.
        stock_name: 종목명 (로그·시그널용).
        current_price: 실시간 현재가.

    Returns:
        Signal(BUY) 또는 None (시그널 없음)
    """
    df = _get_cached_daily_prices(stock_code)
    if df.empty or len(df) < RSI_PERIOD + 1:
        return None

    live_df = build_live_daily_df(df, current_price, datetime.now().strftime("%Y%m%d"))

    rsi_series = indicators.calc_rsi(live_df, period=RSI_PERIOD)
    if rsi_series.empty:
        return None

    latest_rsi = rsi_series.iloc[-1]
    if pd.isna(latest_rsi):
        return None
    BOT_STATE.update_stock(stock_code, rsi=round(float(latest_rsi), 2))

    if latest_rsi <= RSI_BUY_THRESHOLD:
        logger.info("RSI 매수 조건 충족: %s(%s) RSI=%.2f", stock_name, stock_code, latest_rsi)
        return Signal(
            stock_code=stock_code,
            stock_name=stock_name,
            action=Action.BUY,
            strength=0.9,  # >= 0.8 → 시장가 주문
            reason=f"RSI({RSI_PERIOD})={latest_rsi:.2f} <= {RSI_BUY_THRESHOLD}",
            quantity=1,  # 요청사항: 항상 1주 매수
        )

    return None


# =============================================================================
# 킬 스위치 (계좌 손실률 모니터링) - 계좌 단위이므로 모든 클라이언트가 공유
# =============================================================================

class KillSwitch:
    """
    계좌 총평가금액이 기준(baseline) 대비 KILL_SWITCH_LOSS_RATE 이상 하락하면
    보유 종목 전량 시장가 매도 후 프로그램 종료 신호를 보낸다.

    기준(baseline)은 프로그램 시작 후 최초로 조회에 성공한 총평가금액이다.
    (더 정교하게 하려면 전일 종가 기준 총자산 등으로 baseline을 대체하세요.)
    """

    def __init__(self, executor: OrderExecutor, loss_rate: Optional[float] = None) -> None:
        """킬 스위치를 만든다 (KIS 호출 없음, baseline 은 첫 check 에서 정한다).

        Args:
            executor: 계좌 공용 주문 실행기 (발동 시 `halt_buys` 를 켜고 청산에 쓴다).
            loss_rate: 발동 손실률(음수, 예 -0.03). None 이면 매번 전역 KILL_SWITCH_LOSS_RATE 를 읽는다.
        """
        self.executor = executor
        self._loss_rate = loss_rate  # None 이면 KILL_SWITCH_LOSS_RATE 전역(대시보드 설정)을 매번 읽음
        self.triggered = False
        self.baseline_total_eval: Optional[float] = None
        self._last_check_ts: float = 0.0
        self._lock = threading.Lock()
        # 처음 정한 기준을 알릴 곳 (세션이 저장 파일에 남겨 같은 날 재시작해도 이 기준을 쓴다)
        self.on_baseline: Optional[Callable[[float], None]] = None
        self.last_failed: List[str] = []  # 마지막 청산에서 팔지 못한 종목 (대시보드 응답에 표시)

    @property
    def loss_rate(self) -> float:
        """발동 손실률 (생성 시 지정값, 없으면 대시보드 설정이 바꾸는 전역값)."""
        return KILL_SWITCH_LOSS_RATE if self._loss_rate is None else self._loss_rate

    def check(self) -> bool:
        """계좌 손실률을 점검하고 기준 이하이면 발동(전량 매도 + 종료 신호)한다.

        모든 종목의 틱 워커 스레드가 부른다. 잔고 조회는 KILL_SWITCH_CHECK_INTERVAL_SEC 에 한 번만,
        잠금 밖에서 한다(느린 조회 동안 다른 종목 스레드가 멈추지 않게). 조회 실패면 판단하지 않는다.

        Returns:
            True: 킬 스위치가 이미 발동되었거나 지금 발동됨 (호출부는 이후 매매 로직을 생략)
        """
        with self._lock:
            if self.triggered:
                return True
            now_ts = time.monotonic()
            if now_ts - self._last_check_ts < KILL_SWITCH_CHECK_INTERVAL_SEC:
                return False
            self._last_check_ts = now_ts

        # 잔고 조회(최대 수 초)는 잠금 밖에서 - 다른 종목 틱 스레드가 기다리지 않게
        total_eval = data_fetcher.get_deposit(self.executor.env_dv).get("total_eval")
        if not total_eval:
            return False

        with self._lock:
            if self.triggered:
                return True

            BOT_STATE.record_equity(total_eval)
            now_iso = datetime.now().isoformat(timespec="seconds")
            baseline = self.baseline_total_eval
            if baseline is None:
                self.baseline_total_eval = float(total_eval)
                logger.info("킬 스위치 기준 자산 설정: %s원", f"{total_eval:,}")
                BOT_STATE.update_kill_switch(baseline=self.baseline_total_eval, total_eval=float(total_eval),
                                             loss_rate=0.0, threshold=self.loss_rate, triggered=False,
                                             checked_at=now_iso)
            else:
                if baseline <= 0:
                    return False

                loss_rate = (total_eval - baseline) / baseline  # 음수면 손실
                BOT_STATE.update_kill_switch(total_eval=float(total_eval), loss_rate=loss_rate,
                                             threshold=self.loss_rate, checked_at=now_iso)
                if loss_rate > self.loss_rate:
                    return False

                self.triggered = True
                self.executor.halt_buys = True  # 이미 확인을 통과해 주문 직전인 다른 종목 매수도 막는다
                BOT_STATE.update_kill_switch(triggered=True)
                BOT_STATE.add_event("kill_switch", f"킬 스위치 발동: 손실률 {loss_rate:.2%}")

        if baseline is None:  # 새 기준 - 저장(파일 I/O)은 잠금 밖에서
            if self.on_baseline is not None:
                self.on_baseline(float(total_eval))
            return False

        logger.critical(
            "킬 스위치 발동! 손실률 %.2f%% (기준 %s원 → 현재 %s원)",
            loss_rate * 100, f"{baseline:,.0f}", f"{total_eval:,.0f}",
        )
        self._liquidate_all_and_signal_shutdown(loss_rate, baseline, float(total_eval))
        return True

    def trigger_manual(self, reason: str = "수동 발동") -> bool:
        """대시보드의 수동 킬 스위치: 전량 매도 후 종료 신호. 이미 발동됐으면 False

        블로킹 KIS 호출(잔고·주문)을 하므로 이벤트 루프에서는 to_thread 로 부른다.

        Args:
            reason: 로그·이벤트에 남길 발동 사유.

        Returns:
            이번 호출로 발동했으면 True.
        """
        with self._lock:
            if self.triggered:
                return False
            self.triggered = True
            self.executor.halt_buys = True
        baseline = self.baseline_total_eval or 0.0
        total = float(data_fetcher.get_deposit(self.executor.env_dv).get("total_eval") or 0)
        loss = (total - baseline) / baseline if baseline > 0 and total > 0 else 0.0
        logger.critical("킬 스위치 %s", reason)
        BOT_STATE.update_kill_switch(triggered=True)
        BOT_STATE.add_event("kill_switch", f"킬 스위치 {reason}")
        self._liquidate_all_and_signal_shutdown(loss, baseline, total)
        return True

    def _liquidate_all_and_signal_shutdown(self, loss_rate: float, baseline: float, total_eval: float) -> List[str]:
        """
        미체결 주문 취소 → 보유 종목 전량 시장가 매도(종목마다 최대 3번) → 남은 보유 보고 → 프로그램 종료 신호.

        종목 하나의 매도 실패/예외가 다른 종목 매도나 종료 신호를 막지 않도록 종목별로 격리하고, 종료 신호는
        finally 에서 반드시 보낸다. 미체결 주문을 먼저 취소하는 이유: 걸려 있는 매도 주문이 수량을 잡고 있으면 전량
        매도가 거부되고, 걸려 있는 매수 주문은 청산 뒤에 체결돼 새 보유가 생긴다. 잔고는 캐시를 비우고
        `get_holdings_checked` 로 조회하며(실패를 '보유 없음'으로 보지 않음) 실패하면 3번까지 다시 묻는다.
        매도는 방금 조회한 잔고 수량으로 `verify_holding=False` (실행기의 오래된 보유 캐시에 막히지 않게).

        Args:
            loss_rate: 로그에 표시할 손실률 (비율, -0.03 = -3%).
            baseline: 기준 총평가금액(원).
            total_eval: 현재 총평가금액(원).

        Returns:
            팔지 못한 종목 라벨 목록 (``last_failed`` 에도 남긴다, 잔고 조회 실패면 "잔고 조회 실패").
        """
        failed: list[str] = []
        try:
            logger.critical("킬 스위치 전량 매도 시작 - 기준 자산 %s원, 현재 자산 %s원, 손실률 %.2f%%",
                            f"{baseline:,.0f}", f"{total_eval:,.0f}", loss_rate * 100)
            self._cancel_open_orders()
            holdings = self._holdings_with_retry()
            if holdings is None:
                failed.append("잔고 조회 실패")
                BOT_STATE.add_event("error", "킬 스위치: 잔고 조회 실패로 매도하지 못했습니다 - 수동 매도 필요 (계좌 확인)")
                holdings = pd.DataFrame()
            elif holdings.empty:
                logger.info("킬 스위치: 보유 종목 없음 - 매도할 것이 없습니다")

            for _, row in holdings.iterrows():
                label = f"{row.get('stock_name', '?')}({row.get('stock_code', '?')})"
                try:
                    if not self._sell_with_retry(str(row["stock_code"]), str(row["stock_name"]), int(row["quantity"]),
                                                 label, loss_rate):
                        failed.append(label)
                except Exception:
                    failed.append(label)
                    logger.exception("전량매도 중 예외: %s - 수동 매도 필요", label)
            if not holdings.empty:
                self._report_remaining()
        except Exception:
            logger.exception("킬 스위치 청산 처리 중 예외 - 계좌를 직접 확인하세요")
        finally:
            self.last_failed = list(failed)
            if failed:
                logger.error("킬 스위치 매도 실패 종목: %s", ", ".join(failed))
            logger.critical("킬 스위치로 인해 프로그램 종료 신호 전송 (매도 실패 %d건)", len(failed))
            request_shutdown()
        return failed

    def _cancel_open_orders(self) -> None:
        """걸려 있는 미체결 주문(매수·매도 모두)을 취소한다. 조회·취소 실패는 로그만 남기고 매도를 이어 간다."""
        env = self.executor.env_dv
        orders, ok = data_fetcher.get_pending_orders(env)
        if not ok:
            logger.warning("킬 스위치: 미체결 조회 실패 - 취소 없이 매도합니다")
            return
        for o in orders.to_dict("records"):
            no, code = str(o.get("order_no") or ""), str(o.get("stock_code") or "")
            res = data_fetcher.cancel_order(no, code, int(o.get("unfilled_qty") or 0),
                                            org_no=str(o.get("org_no") or ""), env_dv=env)
            if res.get("success"):
                logger.info("킬 스위치: 미체결 주문 취소 %s (%s)", no, code)
            else:
                logger.error("킬 스위치: 미체결 주문 취소 실패 %s (%s) - %s", no, code, res.get("message"))

    def _holdings_with_retry(self) -> Optional[pd.DataFrame]:
        """최신 잔고 (캐시를 비우고 조회, 실패하면 KILL_SELL_RETRY_SEC 간격으로 3번까지). 끝내 실패면 None."""
        for attempt in range(3):
            data_fetcher.clear_balance_cache()
            holdings = data_fetcher.get_holdings_checked(self.executor.env_dv)
            if holdings is not None:
                return holdings
            logger.warning("킬 스위치: 잔고 조회 실패 (%d/3)", attempt + 1)
            if attempt < 2:
                time.sleep(KILL_SELL_RETRY_SEC)
        return None

    def _sell_with_retry(self, code: str, name: str, qty: int, label: str, loss_rate: float) -> bool:
        """한 종목 전량 시장가 매도. 실패하면 잔고를 다시 보고(이미 팔렸으면 끝) 남은 수량으로 3번까지 시도한다.

        Returns:
            접수됐거나 이미 보유가 없으면 True, 끝내 실패면 False.
        """
        for attempt in range(3):
            sell_signal = Signal(stock_code=code, stock_name=name, action=Action.SELL,
                                 strength=1.0,  # 시장가로 즉시 처리되도록 강한 시그널로 설정
                                 reason=f"킬 스위치 전량매도 (손실률 {loss_rate:.2%})", quantity=qty)
            result = self.executor.execute_signal(sell_signal, verify_holding=False)
            if not result.empty:
                logger.info("전량매도 접수: %s %d주", label, qty)
                _mark_liquidated(code)
                return True
            if attempt < 2:
                logger.warning("전량매도 실패: %s (%d/3) - 다시 시도", label, attempt + 1)
                time.sleep(KILL_SELL_RETRY_SEC)
                again = self._holdings_with_retry()
                if again is not None:
                    row = again[again["stock_code"].astype(str) == code] if not again.empty else again
                    qty = int(row.iloc[0]["quantity"]) if not row.empty else 0
                    if qty <= 0:
                        logger.info("전량매도: %s 은(는) 이미 보유가 없습니다", label)
                        return True
        logger.error("전량매도 실패: %s - 수동 매도 필요", label)
        return False

    def _report_remaining(self) -> None:
        """청산 뒤 잔고를 다시 보고 남은 보유가 있으면 오류 이벤트로 알린다 (조회 실패면 확인 불가로 알림)."""
        data_fetcher.clear_balance_cache()
        holdings = data_fetcher.get_holdings_checked(self.executor.env_dv)
        if holdings is None:
            BOT_STATE.add_event("error", "킬 스위치: 청산 뒤 잔고 확인 실패 - 계좌를 직접 확인하세요")
            return
        left = [f"{r.stock_name}({r.stock_code}) {int(r.quantity)}주" for r in holdings.itertuples() if int(r.quantity) > 0]
        if left:
            msg = "킬 스위치 뒤 남은 보유 - 수동 매도 필요: " + ", ".join(left)
            logger.error(msg)
            BOT_STATE.add_event("error", msg)


def _mark_liquidated(code: str) -> None:
    """킬 스위치 매도를 접수한 관심종목 행의 포지션을 지운다 (화면이 판 종목을 '보유 중'으로 계속 보이지 않게).

    발동 뒤 틱은 킬 스위치 확인에서 돌아가 엔진·종목 행이 더는 갱신되지 않는다. 관심종목이 아니면 행을 만들지 않는다.

    Args:
        code: 매도한 종목코드.
    """
    if code in _active_clients:
        BOT_STATE.update_stock(code, position=None, waiting="킬 스위치 전량 매도")


def request_shutdown() -> None:
    """어느 스레드에서든 안전하게 종료 이벤트를 set 한다."""
    if _main_loop is not None and _main_loop.is_running():
        _main_loop.call_soon_threadsafe(KILL_SWITCH_EVENT.set)
    else:
        KILL_SWITCH_EVENT.set()


# =============================================================================
# 실시간 가격 수신 클라이언트
# =============================================================================

class SignalClient:
    """
    OrderbookWebSocketManager가 요구하는 client 인터페이스(async send_json)를
    구현하는 가상 클라이언트. 블로킹 API 호출은 워커 스레드에서 처리한다.

    실시간 가격이 갱신될 때마다:
        1) 계좌 손실률 킬 스위치를 점검하고,
        2) (킬 스위치 미발동 시) RSI 매수 시그널을 판단하여 1주 매수를 수행한다.
           STRATEGY=scalp(기본)이면 대신 `ScalpEngine` 결정에 따라 매수·매도한다.

    `on_tick` 은 종목별 워커 스레드에서 돌고, 짝 종목 클라이언트가 `scalper` 상태를 읽는다.
    """

    def __init__(
        self,
        stock_code: str,
        stock_name: str,
        executor: OrderExecutor,
        kill_switch: KillSwitch,
        reviewer: Optional[TradeReviewer] = None,
        decision_logger: Optional[DecisionLogger] = None,
    ) -> None:
        """종목 1개용 클라이언트를 만든다 (KIS 호출 없음). STRATEGY=scalp 이면 엔진도 만든다.

        Args:
            stock_code: 종목코드.
            stock_name: 종목명.
            executor: 계좌 공용 주문 실행기.
            kill_switch: 계좌 공용 킬 스위치.
            reviewer: 시그널 검토기 (거부권만). None 이면 검토 없이 통과.
            decision_logger: 검토 결과 기록기. None 이면 기록 안 함.
        """
        self.stock_code = stock_code
        self.stock_name = stock_name
        self.executor = executor
        self.kill_switch = kill_switch
        self.reviewer = reviewer
        self.decision_logger = decision_logger
        self._last_order_ts: float = 0.0
        self._next_review_ts: float = 0.0
        # 초단타
        self.scalper: Optional[ScalpEngine] = ScalpEngine(SCALP_PARAMS) if STRATEGY == "scalp" else None
        # 섀도(가상) 매매: 현재 설정 + 프리셋별 엔진 (주문 없음). 운영 설정이 바뀌면 파라미터를 다시 만든다
        self.shadow: Optional[ShadowBook] = ShadowBook(shadow_variants(SCALP_PARAMS)) if STRATEGY == "scalp" else None
        self._shadow_base: ScalpParams = SCALP_PARAMS
        self._shadow_error_logged = False
        # 시장 스탠스(기준 종목만 씀): 마지막으로 알린 등급, 세션 루프가 다시 받아 둔 전일 종가(`offer_anchor` - 이 종목 틱
        # 스레드가 꺼내 엔진에 넣는다, `_anchor_lock` 으로 보호), 다음 재조회 가능 시각(monotonic, 세션 루프만 씀)
        self._stance_seen: Optional[str] = None
        self._anchor_lock = threading.Lock()
        self._pending_anchor: Optional[float] = None
        self._anchor_next = 0.0
        self._anchor_error_logged = False
        self._regime: Optional[Tuple[float, bool]] = None  # (monotonic ts, approved)
        self._inflight: Optional[asyncio.Future] = None  # 처리 중인 틱 (세션 종료 시 대기)
        self._last_reconcile = 0.0
        self._reconcile_low = 0  # 잔고가 엔진보다 적게 나온 연속 횟수
        self._buy_count_date: Optional[date] = None
        self._buy_count: int = 0
        self._buy_disabled: Optional[str] = None  # BUY_REJECT_CODES 거부를 받으면 사유 - 이 세션 동안 매수 안 함
        self._buy_block_noted: Dict[str, float] = {}  # 막힌 매수 신호 사유 → 마지막으로 알린 틱 시각
        # 응답이 불확실한 주문 - 잔고·미체결로 확정할 때까지 엔진 pending 을 유지해 다시 사거나 팔지 않는다
        self._unresolved: Optional[UnresolvedOrder] = None
        # 마지막으로 확인한(또는 확인된 체결로 계산한) 계좌 보유 수량 - 매도 결과 확인 기준 (매도 전에 다시 묻지 않음)
        self._last_known_qty: Optional[int] = None
        self._needs_sync = False  # 세션 시작 잔고 대조가 실패해 틱에서 다시 대조해야 함 (그 전에는 신규 매수 보류)
        self._next_sync_ts = 0.0

    async def send_json(self, data: Dict[str, Any]) -> None:
        """폴링 매니저가 넘긴 호가 payload 를 워커 스레드의 `on_tick` 으로 처리한다 (이벤트 루프에서 실행).

        틱 처리 예외는 여기서 삼킨다(매니저로 올라가면 연속 실패로 구독이 해제됨).
        취소만 전파하며, 이미 시작된 워커 스레드 처리는 `_inflight` 로 남겨 세션 정리 때 기다린다.

        Args:
            data: `OrderbookWebSocketManager._build_payload` 형식. type 이 orderbook 이 아니거나
                현재가가 없으면 무시한다.
        """
        if data.get("type") != "orderbook":
            return

        current_price = data.get("data", {}).get("current_price")
        if not current_price:
            return

        # 틱 처리 예외는 여기서 격리한다. 예외가 매니저로 올라가면 구독이 해제되어
        # 해당 종목 감시가 조용히 멈추기 때문.
        # 폴링 태스크가 취소돼도 워커 스레드의 틱 처리(주문·체결 확인)는 멈추지 않는다.
        # 세션 정리가 그 결과를 기다릴 수 있도록 future 를 들고 있고, 취소는 shield 로 이 대기에만 적용한다.
        fut = asyncio.ensure_future(asyncio.to_thread(self.on_tick, int(current_price), data.get("data")))
        self._inflight = fut
        try:
            await asyncio.shield(fut)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("틱 처리 예외 (%s) - 다음 틱에서 계속", self.stock_code)

    def _buys_today(self) -> int:
        """오늘 매수 주문 횟수 (날짜가 바뀌면 0 으로 초기화)."""
        today = date.today()
        if self._buy_count_date != today:
            self._buy_count_date = today
            self._buy_count = 0
        return self._buy_count

    def _position_pct(self, current_price: int, quantity: int) -> Optional[float]:
        """(기존 보유 평가액 + 신규 매수금액) / 총평가금액 × 100. 총평가금액 조회 실패 시 None

        Args:
            current_price: 현재가.
            quantity: 신규 매수 수량 (0 이면 현재 비중).

        Returns:
            비중(%) 또는 None. 잔고 캐시 만료 시 블로킹 KIS 조회를 한다.
        """
        total_eval = data_fetcher.get_deposit(self.executor.env_dv).get("total_eval") or 0
        if total_eval <= 0:
            return None
        position = self.executor.position_manager.get_position(self.stock_code) or {}
        held_value = float(position.get("eval_amount") or 0)
        return (held_value + current_price * quantity) / total_eval * 100

    def _exceeds_position_limit(self, current_price: int, quantity: int) -> bool:
        """기존 보유 평가액 + 신규 매수금액이 총평가금액의 MAX_POSITION_PCT 를 넘는지

        Args:
            current_price: 현재가.
            quantity: 신규 매수 수량.

        Returns:
            넘거나 총평가금액 조회 실패(확인 불가 → 매수 생략)면 True.
        """
        pct = self._position_pct(current_price, quantity)
        if pct is None:
            logger.warning("총평가금액 조회 실패 - 비중 한도 확인 불가로 매수 생략: %s", self.stock_name)
            return True
        if pct > MAX_POSITION_PCT:
            logger.warning(
                "종목 비중 한도 초과 - 매수 생략: %s %.1f%% > %.1f%%", self.stock_name, pct, MAX_POSITION_PCT
            )
            return True
        return False

    def _review(self, signal: Signal, current_price: int, orderbook: Optional[Dict[str, Any]]) -> Optional[Signal]:
        """
        AI 검토기로 매수 시그널을 승인/거절한다. 승인 시 검토 요약을 reason 에 붙인 새 Signal,
        거절 시 None. 검토기가 없으면 원 시그널을 그대로 반환.

        검토기는 거부권만 가진다(수량·한도는 코드). fail-closed: 일봉 조회 실패·검토기 예외도 거절.
        워커 스레드에서 블로킹 호출(일봉·뉴스·투자자)을 한다.

        Args:
            signal: 검토할 매수 시그널.
            current_price: 현재가.
            orderbook: 호가 dict (검토 피처용, 없으면 None).

        Returns:
            승인 시 reason 을 덧붙인 새 Signal (frozen 이라 replace), 거절 시 None.
        """
        if self.reviewer is None:
            return signal

        daily = _get_cached_daily_prices(self.stock_code)
        if daily.empty:
            return None
        live = build_live_daily_df(daily, current_price, datetime.now().strftime("%Y%m%d"))
        news, flows = _market_extras.get(self.stock_code, self.executor.env_dv)
        position_pct = self._position_pct(current_price, 0)
        ctx = build_trade_context(
            self.stock_code, self.stock_name, live, current_price,
            action=signal.action.name, signal_reason=signal.reason,
            orderbook=orderbook, position_pct=position_pct,
            investor_flows=flows, news=news,
        )

        try:
            decision = self.reviewer.review(ctx)
        except Exception:
            logger.exception("검토기 예외 - 매수 거절 (%s)", self.stock_code)
            return None
        if self.decision_logger is not None:
            self.decision_logger.write(ctx, decision, {"env_dv": self.executor.env_dv})

        logger.info("시그널 검토 %s(%s): %s", self.stock_name, self.stock_code, decision.summary())
        BOT_STATE.update_stock(self.stock_code, last_review={
            "ts": datetime.now().isoformat(timespec="seconds"), "approved": decision.approved,
            "confidence": decision.confidence, "source": decision.source, "summary": decision.summary()})
        BOT_STATE.add_event("review", f"{self.stock_name} {decision.summary()}", code=self.stock_code,
                            approved=decision.approved)
        if not decision.approved:
            return None
        return dataclasses.replace(signal, reason=f"{signal.reason} | {decision.summary()}")

    # ------------------------------------------------------------------ 초단타

    def _paired_exposure(self) -> Optional[str]:
        """
        짝 종목(반대 방향 ETF)이 초단타 포지션을 보유 중이거나 주문 처리 중이면 그 종목명.
        양쪽을 동시에 들면 손익이 상쇄되고 수수료만 두 번 나가므로 막는다.
        엔진은 결정을 내면서 pending 을 먼저 세우므로, 두 종목이 같은 순간 신호를 내도 서로를 보고 둘 다 막힌다.

        Returns:
            짝 종목명 또는 None (짝이 없거나 비어 있음). 엔진 상태만 보며 KIS 호출은 없다.
        """
        partner = PAIRS.get(self.stock_code)
        other = _active_clients.get(partner) if partner else None
        if other is None or other.scalper is None:
            return None
        if other.scalper.position is not None or other.scalper.pending:
            return other.stock_name
        return None

    def _regime_ok(self, current_price: int, orderbook: Dict[str, Any]) -> Optional[bool]:
        """
        초단타 진입 전 시장 국면 검토. 검토 맥락(일봉·뉴스·수급 조회)은 초 단위로 만들기엔 느리므로
        SCALP_REGIME_TTL_SEC 동안 결과를 재사용한다. 검토기가 없으면(off) 항상 통과.

        일봉 조회가 실패하면 검토기를 부르지 못한 것이라 거절로 남기거나 재사용하지 않는다 - 매수는 그대로 막고(fail-closed)
        호출부가 SCALP_REGIME_RETRY_SEC 뒤 다시 본다 (2026-10-28 실전: 끊김 중 조회 실패 2건이 '시장 국면 검토 거절'로
        남아 300초씩 막혔다).

        Args:
            current_price: 현재가.
            orderbook: 호가 dict.

        Returns:
            승인(캐시 포함)이면 True, 거절이면 False (거절도 TTL 동안 재사용), 일봉 조회 실패면 None.
        """
        if self.reviewer is None or getattr(self.reviewer, "name", "") == "off":
            return True
        now = time.monotonic()
        if self._regime and now - self._regime[0] < SCALP_REGIME_TTL_SEC:
            return self._regime[1]
        if _get_cached_daily_prices(self.stock_code).empty:  # 성공한 조회는 캐시돼 아래 검토가 그대로 쓴다
            return None
        probe = Signal(self.stock_code, self.stock_name, Action.BUY, 0.9, "초단타 국면 검토", quantity=1)
        approved = self._review(probe, current_price, orderbook) is not None
        self._regime = (now, approved)
        return approved

    def _scalp_state(self, price: int) -> None:
        """엔진 포지션·오늘 손익·대기 사유를 BOT_STATE 에 기록 (대시보드 표시용)."""
        eng = self.scalper
        assert eng is not None
        pos = eng.position
        stance = eng.market_stance if SCALP_PARAMS.stance else None  # 적용 중인 시장 스탠스만 (꺼져 있으면 없음)
        BOT_STATE.update_stock(
            self.stock_code,
            strategy="scalp",
            position={"qty": pos.qty, "entry": pos.entry, "pnl_pct": round(eng.unrealized_pct(price) or 0, 3),
                      "tp_pct": round(pos.targets.tp_pct, 3) if pos.targets else None,
                      "sl_pct": round(pos.targets.sl_pct, 3) if pos.targets else None,
                      "vol_pct": pos.targets.vol_pct if pos.targets else None,
                      "adds": pos.adds, "stop_floor": pos.stop_floor, "riding": eng.riding_trend(time.time(), price)}
            if pos else None,
            trades_today=eng.trades_today,
            pnl_today=round(eng.realized_pnl_today()),
            waiting=(f"주문 결과 확인 중 ({time.time() - self._unresolved.ts:.0f}초)" if self._unresolved
                     else "주문 처리 중" if eng.pending
                     else ("보유 중" + (" · 하락 국면" if eng.down_regime() else "")) if pos
                     else eng.last_block),
            regime=eng.down_regime(),
            stance={"grade": stance.grade, "mult": stance.mult, "day_pct": stance.day_pct} if stance else None,
        )

    def _reconcile_scalp(self, now: float, price: int, ts: float) -> None:
        """
        엔진 추적 수량이 실제 잔고보다 많으면 하향 조정 (체결 누락·수동 매도 대비, 기존 보유분은 무시).
        조회 실패는 판단하지 않고, 체결 반영 지연을 피하려고 매수 직후 SCALP_RECONCILE_SEC 동안은 보지 않으며,
        두 번 연속 적게 나와야 줄인다. 한 번의 잘못된 조회로 포지션(손절·익절)을 잃지 않게 하려는 것.
        줄어든 수량은 현재가로 청산한 것으로 손익을 기록한다(하루 손실 한도·화면 손익에서 빠지지 않게).

        Args:
            now: time.monotonic() 값 (대조 주기 판단).
            price: 현재가 (줄어든 수량의 추정 청산가).
            ts: 틱 시각(epoch 초).
        """
        eng = self.scalper
        assert eng is not None
        if not eng.position or eng.pending or now - self._last_reconcile < SCALP_RECONCILE_SEC:
            return
        self._last_reconcile = now
        qty = self.executor.position_manager.fresh_holding_quantity(self.stock_code)
        if qty is None:
            return
        self._last_known_qty = qty
        if qty >= eng.position.qty:
            self._reconcile_low = 0
            return
        self._reconcile_low += 1
        if self._reconcile_low < 2:
            return
        self._reconcile_low = 0
        before = eng.position.qty
        eng.reconcile(qty, price, ts)  # 위에서 '보유가 엔진보다 적음·결과 대기 없음' 을 확인했으므로 항상 줄인다
        booked = eng.trades[-1]
        note = f" (줄어든 {before - max(qty, 0)}주를 현재가 {price:,}원으로 추정 손익 {booked.pnl:+,.0f}원 기록)"
        logger.warning("잔고 대조: %s 엔진 %d주 → 잔고 %d주로 조정%s", self.stock_name, before, qty, note)
        BOT_STATE.add_event("order", f"잔고 대조 {self.stock_name}: 엔진 {before}주 → 잔고 {qty}주{note}",
                            code=self.stock_code, ok=False)
        self._persist()
        _save_pnl_today()

    def _daily_loss_hit(self) -> Optional[float]:
        """하루 손실 한도에 걸렸으면 오늘 초단타 실현손익 합(원), 아니면 None (한도 0 = 끔).

        계좌 전체(세션의 모든 종목 엔진 + 이 종목 + 같은 날 앞 세션들) 합으로 본다. 처음 걸린 날에만 경고 로그·이벤트를
        남긴다. KIS 호출 없음 (엔진이 누적한 추정 손익).
        """
        global _loss_limit_day
        if DAILY_LOSS_LIMIT <= 0:
            return None
        engines = {id(c.scalper): c.scalper for c in [*_active_clients.values(), self] if c.scalper is not None}
        total = _pnl_carry_today() + sum(e.realized_pnl_today() for e in engines.values())
        if total > -DAILY_LOSS_LIMIT:
            return None
        today = date.today()
        with _loss_limit_lock:
            first = _loss_limit_day != today
            _loss_limit_day = today
        if first:
            logger.warning("하루 손실 한도 도달: 오늘 초단타 실현손익 %s원 (한도 -%s원) - 오늘 신규 매수 중지",
                           f"{total:+,.0f}", f"{DAILY_LOSS_LIMIT:,}")
            BOT_STATE.add_event("system", f"하루 손실 한도 도달 (오늘 {total:+,.0f}원 / 한도 -{DAILY_LOSS_LIMIT:,}원) "
                                "- 오늘 신규 매수 중지, 보유분 청산은 계속", notify=True)
        return total

    def _scalp_buy_block(self, decision: ScalpDecision, current_price: int, orderbook: Dict[str, Any],
                         ask: Optional[float]) -> Tuple[Optional[ScalpDecision], str, float]:
        """
        매수 전 확인 (하루 손실 한도·짝 종목·주문 상한·국면 검토·비중·매수 가능). 통과하면 (수량 조정된 결정, "", 0),
        막히면 (None, 사유, 재시도 대기초).

        뉴스 스탠스는 여기서 보지 않는다(2026-10-29 - 초단타 스탠스는 엔진의 시장 스탠스, 뉴스는 자산배분 15:10 전용).

        블로킹 KIS 호출(잔고·매수가능·검토기)을 한다. 막히면 호출부가 `order_failed` 로 엔진에 알린다.

        Args:
            decision: 엔진의 BUY 결정 (신규·추가매수).
            current_price: 현재가.
            orderbook: 호가 dict.
            ask: 매도1 호가 (주문 상한은 현재가와 이것 중 큰 값 기준).

        Returns:
            (결정 또는 None, 막힌 사유, 재시도 대기 초).
        """
        if self._buy_disabled:
            return None, self._buy_disabled, 3600
        if self._needs_sync:  # 계좌 보유를 모르면 저장된 봇 포지션 위에 겹쳐 살 수 있다
            return None, "세션 시작 잔고 확인 전 - 신규 매수 보류", HOLDINGS_SYNC_TICK_SEC
        lost = self._daily_loss_hit()
        if lost is not None:
            return None, f"하루 손실 한도 도달 (오늘 {lost:+,.0f}원)", 600
        blocker = self._paired_exposure()
        if blocker:
            return None, f"반대 종목({blocker}) 보유 중", 5
        # 시장가 매수는 매도1 호가 이상에서 체결되므로 상한은 매도1 기준으로 본다
        capped = cap_order_qty(decision.qty, max(float(current_price), float(ask or 0)))
        if capped < 1:
            return None, f"1주 가격이 주문 상한({MAX_ORDER_AMOUNT:,}원) 초과", 300
        if capped != decision.qty:
            decision = dataclasses.replace(decision, qty=capped)
        regime = self._regime_ok(current_price, orderbook)
        if regime is None:
            return None, "국면 검토 보류 - 일봉 조회 실패", SCALP_REGIME_RETRY_SEC
        if not regime:
            return None, "시장 국면 검토 거절", SCALP_REGIME_TTL_SEC
        if self._exceeds_position_limit(current_price, decision.qty):
            return None, "종목 비중 한도", 60
        buyable = data_fetcher.get_buyable_amount(self.stock_code, current_price, self.executor.env_dv)
        if buyable.get("quantity", 0) < decision.qty:
            return None, f"매수 가능 수량 부족 ({buyable.get('quantity', 0)} < {decision.qty})", 60
        return decision, "", 0

    def _on_tick_scalp(self, current_price: int, orderbook: Dict[str, Any]) -> None:
        """초단타 틱 처리: 잔고 대조 → 엔진 판단 → 결정이 있으면 주문 (워커 스레드).

        주문 처리 중 예외가 나면 엔진의 pending 을 `order_failed` 로 풀어 종목이 멈추지 않게 한다.

        Args:
            current_price: 현재가.
            orderbook: 호가 dict (없으면 빈 dict).
        """
        eng = self.scalper
        assert eng is not None
        eng.params = SCALP_PARAMS  # 대시보드 설정 변경을 즉시 반영
        ts = time.time()
        bids, asks = orderbook.get("bid_prices") or [None], orderbook.get("ask_prices") or [None]
        anchor = self._take_anchor()
        if anchor is not None:  # 세션 루프가 다시 받은 기준 종목 전일 종가 - 엔진 상태는 이 종목 스레드에서만 바꾼다
            day = datetime.fromtimestamp(ts).strftime("%Y%m%d")  # 이 틱의 날짜에 쓴다
            eng.set_prev_close(anchor, day)
            if self.shadow is not None:
                self.shadow.set_prev_close(anchor, day)
        eng.market_regime = self._market_regime()
        # 시장 스탠스: 기준 종목 자신은 엔진이 이 틱에 계산한 자기 등급(전일 종가가 처음 들어간 틱·등급이 바뀐 틱에 앞
        # 등급으로 정하지 않게), 다른 종목은 기준 종목 엔진의 지금 값 - 기준 종목 폴링 간격만큼 늦는 것은 그대로다
        eng.self_stance = self.stock_code == REGIME_REF and applies_to(self.stock_name)
        if not eng.self_stance:
            eng.market_stance = self._market_stance()
        try:
            if self._needs_sync:
                self._retry_sync(ts)
            if self._unresolved is not None:
                self._check_unresolved(ts)
            self._reconcile_scalp(time.monotonic(), current_price, ts)
            decision = eng.on_tick(ts, current_price, orderbook.get("total_bid_volume"),
                                   orderbook.get("total_ask_volume"), bids[0], asks[0])
            if self.stock_code == REGIME_REF:
                self._note_stance(eng.stance)
            if decision is None:
                self._scalp_state(current_price)
                return
            # 엔진은 결정을 내면서 pending 을 세운다. 여기서 예외가 나 결과를 알리지 못하면 이 종목(과 짝 종목)이
            # 세션 내내 멈추므로, 알리지 못한 결정은 실패로 돌려 다음에 다시 판단하게 한다.
            try:
                self._execute_scalp(decision, current_price, orderbook, asks[0], ts)
            except Exception:
                logger.exception("초단타 주문 처리 예외 (%s)", self.stock_code)
                if eng.pending:
                    eng.order_failed(ts, retry_after_sec=10, reason="처리 오류 후 대기")
            self._scalp_state(current_price)
        finally:  # 실제 주문 처리 뒤에 (가상 매매가 주문을 늦추지 않게), 예외가 나도 같은 틱으로 - 실제 엔진이 쓴 값
            self._on_tick_shadow(ts, current_price, orderbook, bids[0], asks[0], eng.market_stance)

    def offer_anchor(self, prev_close: float) -> None:
        """세션 루프가 다시 받은 기준 종목 전일 종가를 넣어 둔다 - 이 종목의 다음 틱이 꺼내 엔진·가상 엔진에 넣는다.

        아직 꺼내지 않은 값이 있으면 그대로 둔다 (세션 루프는 그동안 다시 묻지 않는다).

        Args:
            prev_close: 전일 종가 (0 보다 큼).
        """
        with self._anchor_lock:
            if self._pending_anchor is None:
                self._pending_anchor = prev_close

    @property
    def anchor_pending(self) -> bool:
        """넣어 둔 전일 종가를 이 종목 틱이 아직 꺼내지 않았는지 (세션 루프가 다시 묻지 않으려고 본다)."""
        with self._anchor_lock:
            return self._pending_anchor is not None

    def _take_anchor(self) -> Optional[float]:
        """넣어 둔 전일 종가를 꺼내고 비운다 (이 종목 틱 스레드, 없으면 None)."""
        with self._anchor_lock:
            anchor, self._pending_anchor = self._pending_anchor, None
        return anchor

    def _market_stance(self) -> Optional[MarketStance]:
        """시장 스탠스: 기준 종목(REGIME_REF) 엔진이 계산한 값 - 시장 국면과 달리 기준 종목 자신에도 적용한다(시장 그 자체).
        기준 종목 자신은 이 값을 주입받지 않고 엔진이 그 틱에 계산한 값을 쓴다(`ScalpEngine.self_stance`).

        기준 종목이 관심종목에 없거나 초단타가 아니거나, 이 종목이 인버스(종목명 '인버스')면 None(중립). 다른 종목 스레드의
        엔진 속성을 읽기만 한다(불변 객체를 통째로 바꾸므로 잠금 불필요 - 시장 국면과 같은 방식).
        """
        if not applies_to(self.stock_name):
            return None
        ref = _active_clients.get(REGIME_REF)
        if ref is None or ref.scalper is None:
            return None
        return ref.scalper.stance

    def _note_stance(self, stance: Optional[MarketStance]) -> None:
        """기준 종목: 시장 스탠스 등급이 바뀌면 system 이벤트·로그 (설정이 켜져 있을 때만, 급락에 들고 날 때만 외부 알림).

        꺼져 있는 동안의 바뀜은 조용히 따라만 가서, 켜는 순간 지금 등급부터 알린다. 등급이 없어지면(날짜 바뀜 등) 조용히 지운다.

        Args:
            stance: 기준 종목 엔진의 지금 값.
        """
        grade = stance.grade if stance is not None and SCALP_PARAMS.stance else None
        prev = self._stance_seen
        if grade == prev:
            return
        self._stance_seen = grade
        if stance is None or grade is None:
            return
        change = f"{prev}→{grade}" if prev else grade
        msg = (f"시장 스탠스 {change} ({self.stock_name} 전일 대비 {stance.day_pct:+.2f}%) - 초단타 {stance.effect()}")
        logger.info(msg)
        BOT_STATE.add_event("system", msg, notify=stance.blocks or prev == GRADES[0])

    def _market_regime(self) -> Optional[str]:
        """스테이지 1 시장 기준 종목(REGIME_REF)의 하락 국면 사유. 자신이 기준이거나 기준이 관심종목에 없으면 None.

        다른 종목 스레드의 엔진 속성을 읽기만 한다(문자열 교체라 잠금 불필요 - 짝 종목 확인과 같은 방식).
        """
        ref = _active_clients.get(REGIME_REF)
        if ref is None or ref is self or ref.scalper is None:
            return None
        return ref.scalper.regime

    def _shadow_market_regimes(self) -> Dict[str, Optional[str]]:
        """섀도 변형별 시장 기준 국면: 기준 종목(REGIME_REF)의 **같은 변형** 가상 엔진 국면 사유.

        실제 엔진 값을 모든 변형에 넣으면 '국면 끔' 변형도 시장 국면으로 막히고, 실제 국면이 꺼져 있으면 '국면 켬'
        변형은 시장 국면을 못 받는다. 자신이 기준이거나 기준에 섀도가 없으면 빈 dict (모든 변형 None).
        """
        ref = _active_clients.get(REGIME_REF)
        if ref is None or ref is self or ref.shadow is None:
            return {}
        return {k: e.regime for k, e in list(ref.shadow.engines.items())}

    def _on_tick_shadow(self, ts: float, price: int, orderbook: Dict[str, Any],
                        bid: Optional[float], ask: Optional[float], stance: Optional[MarketStance] = None) -> None:
        """같은 틱을 섀도(가상) 엔진들에 넣고 가상 청산을 기록한다. 주문·KIS 호출 없음.

        운영 설정이 바뀌었으면(SCALP_PARAMS 객체가 바뀜) 변형 파라미터를 다시 만든다. 예외는 삼키고
        종목별로 처음 한 번만 스택을 남긴다(매 틱 같은 오류로 로그가 넘치지 않게) - 실제 매매에 영향 없음.

        Args:
            ts: 틱 시각(epoch 초).
            price: 현재가.
            orderbook: 호가 dict (총잔량).
            bid: 매수1 호가.
            ask: 매도1 호가.
            stance: 실제 엔진에 넣은 시장 스탠스 (모든 변형에 같은 값 - 켬/끔은 변형 파라미터가 가른다).
        """
        if not SHADOW_ENABLED or self.shadow is None:
            return
        try:
            if SCALP_PARAMS is not self._shadow_base:
                self.shadow.set_params(shadow_variants(SCALP_PARAMS))
                self._shadow_base = SCALP_PARAMS
            closed = self.shadow.on_tick(ts, price, orderbook.get("total_bid_volume"),
                                         orderbook.get("total_ask_volume"), bid, ask, self._shadow_market_regimes(),
                                         stance)
            for variant, trade in closed:
                record_shadow(self.stock_code, self.stock_name, variant, trade)
        except Exception:
            if not self._shadow_error_logged:
                self._shadow_error_logged = True
                logger.exception("섀도 매매 처리 예외 (%s) - 실제 매매에는 영향 없음", self.stock_code)

    def close_shadow(self) -> None:
        """세션 종료 시 남은 가상 포지션을 마지막 틱으로 청산·기록한다 (섀도가 없거나 꺼져 있으면 아무것도 안 함)."""
        if not SHADOW_ENABLED or self.shadow is None:
            return
        for variant, trade in self.shadow.close_all("세션 종료"):
            record_shadow(self.stock_code, self.stock_name, variant, trade)

    def _note_buy_block(self, decision: ScalpDecision, price: int, why: str, ts: float) -> None:
        """주문 전 확인에서 막힌 매수 신호를 로그·대시보드 이벤트로 남긴다 (같은 사유는 BUY_BLOCK_NOTE_SEC 에 한 번).

        엔진의 대기 사유(`last_block`)는 다음 틱에 다른 사유로 덮이므로, 이것이 없으면 신호가 났는데 왜 주문이
        없었는지 기록에 남지 않는다 (2026-10-12 실전: 주문 상한에 막힌 KODEX 200 매수 신호 2건).

        Args:
            decision: 막힌 매수(신규·추가) 결정.
            price: 현재가.
            why: 막힌 사유.
            ts: 틱 시각(epoch 초) - 다시 알릴 간격의 기준.
        """
        last = self._buy_block_noted.get(why)
        if last is not None and ts - last < BUY_BLOCK_NOTE_SEC:
            return
        self._buy_block_noted[why] = ts
        logger.info("초단타 매수 신호 보류: %s %d주 @ %s원 - %s (신호: %s)", self.stock_name, decision.qty,
                    f"{price:,}", why, decision.reason)
        BOT_STATE.add_event("signal", f"초단타 매수 신호 보류 {self.stock_name} {decision.qty}주 @ {price:,}원 - {why} "
                            f"(신호: {decision.reason})", code=self.stock_code)

    def _execute_scalp(self, decision: ScalpDecision, current_price: int, orderbook: Dict[str, Any],
                       ask: Optional[float], ts: float) -> None:
        """엔진 결정을 주문으로 실행하고 결과를 엔진에 알린다 (confirm_* 또는 order_failed, 결과 불명이면 확인 대기).

        매수는 사전 확인을 거치고, 주문 전 잔고 조회가 실패하면 매수하지 않는다(결과 확인 기준이 없어서).
        매도는 엔진 추적 수량으로 `verify_holding=False` 이고 주문 전에 잔고를 다시 묻지 않는다 - 마지막으로 확인한
        수량(`_last_known_qty`)이 결과 확인 기준이다(손절이 잔고 조회 줄에 서서 늦어지지 않게). 블로킹 KIS 호출을 한다.

        Args:
            decision: 엔진 결정.
            current_price: 현재가.
            orderbook: 호가 dict.
            ask: 매도1 호가.
            ts: 결정한 틱 시각(epoch 초) - 엔진 통지에 그대로 쓴다.
        """
        eng = self.scalper
        assert eng is not None
        pm = self.executor.position_manager
        is_buy = decision.action == "BUY"

        def hold_buy(why: str, wait: float) -> None:
            """매수 결정을 주문 없이 거둔다: 엔진이 wait 초 뒤 다시 판단하게 하고, 막힌 사유를 로그·이벤트로 남긴다."""
            eng.order_failed(ts, retry_after_sec=wait, reason=why)
            self._note_buy_block(decision, current_price, why, ts)

        if is_buy:
            checked, why, wait = self._scalp_buy_block(decision, current_price, orderbook, ask)
            if checked is None:
                hold_buy(why, wait)
                return
            decision = checked

        # 주문 전 잔고: 주문 응답이 없을 때(타임아웃) 실제 체결 여부를 잔고 변화로 확인하는 기준
        if not is_buy:
            pre_qty = self._last_known_qty
        else:
            pre_qty = pm.fresh_holding_quantity(self.stock_code)
            if pre_qty is None:
                hold_buy("잔고 조회 실패 - 매수 보류", 30)
                return
            self._last_known_qty = pre_qty
            partner = PAIRS.get(self.stock_code)
            if partner and pm.get_holding_quantity(partner) > 0:  # 엔진이 모르는 짝 보유분 (재시작·수동 매수)
                name = _active_clients[partner].stock_name if partner in _active_clients else partner
                hold_buy(f"반대 종목({name}) 계좌 보유 중", 60)
                return
            if self.kill_switch.triggered:  # 확인하는 사이 다른 종목 스레드에서 발동됐을 수 있음
                hold_buy("킬 스위치 발동", 3600)
                return

        signal = Signal(
            stock_code=self.stock_code, stock_name=self.stock_name,
            action=Action.BUY if is_buy else Action.SELL,
            strength=0.9 if is_buy else 1.0,  # 둘 다 시장가
            reason=f"초단타 {decision.reason}", quantity=decision.qty,
        )
        logger.info("초단타 %s %s %d주 @ %s원 - %s", "매수" if is_buy else "매도", self.stock_name,
                    decision.qty, f"{current_price:,}", decision.reason)
        # 매도는 엔진 추적 수량으로 (잔고 캐시가 방금 체결을 못 보여 매도가 막히는 것 방지)
        result = self.executor.execute_signal(signal, verify_holding=False)
        if result.empty:
            code = result.attrs.get("error_code", "")
            if is_buy and code in BUY_REJECT_CODES:
                self._disable_buys(decision, code, result.attrs.get("error_msg", ""), ts)
                return
            self._scalp_order_failed(decision, current_price, ts, pre_qty, _uncertain(result))
            return
        self._scalp_order_filled(decision, current_price, ts, str(result.iloc[0].get("ODNO", "")))
        if pre_qty is not None:  # 확인된 체결로 계좌 보유를 갱신 (다음 매도 결과 확인 기준)
            self._last_known_qty = pre_qty + decision.qty if is_buy else max(0, pre_qty - decision.qty)

    def _scalp_order_filled(self, decision: ScalpDecision, price: int, ts: float, order_no: str = "",
                            note: str = "") -> None:
        """체결(접수 성공 또는 잔고로 확인)을 엔진에 알리고 이벤트를 남긴다.

        매수 체결 뒤에는 대조 시계를 리셋해 SCALP_RECONCILE_SEC 동안 옛 잔고로 대조하지 않게 한다.
        시장가라 현재가 체결을 가정한다(손익은 추정치).

        Args:
            decision: 체결된 결정 (수량은 실제 확인 수량으로 바뀌었을 수 있음).
            price: 체결 가정 가격.
            ts: 틱 시각(epoch 초).
            order_no: 주문번호 (없으면 빈 문자열).
            note: 이벤트 문구에 덧붙일 설명.
        """
        eng = self.scalper
        assert eng is not None
        if decision.action == "BUY":
            is_add = eng.position is not None
            eng.confirm_buy(decision.qty, price, ts)  # 시장가: 현재가 체결 가정 (손익은 추정치). 보유 중이면 추가매수
            self._last_reconcile = time.monotonic()  # 체결이 잔고에 반영될 시간을 준다
            self._reconcile_low = 0
            self._buy_count += 1
            pos = eng.position
            assert pos is not None
            detail = (f" → 합계 {pos.qty}주 평균 {pos.entry:,.0f}원, 손절선 {pos.stop_floor:,.0f}원(본전)"
                      if is_add and pos.stop_floor else "")
            BOT_STATE.add_event("order", f"초단타 {'추가매수' if is_add else '매수'} {self.stock_name} {decision.qty}주 "
                                f"@ {price:,}원 - {decision.reason}{detail}{note}", code=self.stock_code, ok=True,
                                order_no=order_no)
            self._persist()
        else:
            trade = eng.confirm_sell(price, ts, decision.reason)
            BOT_STATE.add_event("order", f"초단타 매도 {self.stock_name} {trade.qty}주 @ {price:,}원 "
                                f"{trade.net_pct:+.2f}% ({trade.pnl:+,.0f}원) - {decision.reason}{note}",
                                code=self.stock_code, ok=True, order_no=order_no, side="SELL",
                                pnl=trade.pnl, net_pct=trade.net_pct, mfe_pct=trade.mfe_pct, mae_pct=trade.mae_pct)
            self._persist()
            _save_pnl_today()

    def _disable_buys(self, decision: ScalpDecision, code: str, msg: str, ts: float) -> None:
        """계좌 조건 거부(BUY_REJECT_CODES)를 받은 종목의 매수를 이 세션 동안 멈춘다 (매도·보유분 청산은 계속).

        확정 거부라 체결됐을 리 없으므로 잔고 확인 없이 엔진에 실패를 알린다. 경고·이벤트는 한 번만 남는다
        (이후 매수 결정은 `_scalp_buy_block` 첫 단계에서 주문 없이 막힌다).

        Args:
            decision: 거부된 매수 결정.
            code: KIS 오류 코드.
            msg: KIS 오류 메시지.
            ts: 틱 시각(epoch 초).
        """
        eng = self.scalper
        assert eng is not None
        self._buy_disabled = f"매수 불가 [{code}] {BUY_REJECT_CODES[code]}"
        eng.order_failed(ts, retry_after_sec=3600, reason=self._buy_disabled)
        logger.warning("%s 매수 중지 (이번 세션): [%s] %s", self.stock_name, code, msg)
        BOT_STATE.add_event("order", f"초단타 매수 중지 {self.stock_name} - {self._buy_disabled} "
                            f"(KIS: {msg}). 오늘은 이 종목을 매수하지 않습니다 - {decision.reason}",
                            code=self.stock_code, ok=False, notify=True)

    def _scalp_order_failed(self, decision: ScalpDecision, price: int, ts: float, pre_qty: Optional[int],
                            uncertain: bool = True) -> None:
        """
        주문 실패 응답 처리. 확인 없이 재주문하면 매수는 두 배가 되고(첫 물량은 손절 없이 방치), 매도는 기존 보유분까지
        판다 - 그래서 결과가 불확실하면(uncertain: 응답을 기다리다 끊김) 확정될 때까지 이 종목을 묶는다.

        - 확정 실패(거부 응답·보내기 전 실패): 체결됐을 리 없으니 재시도 대기만 건다(매수 10초·매도 2초). 매도는 계좌가
          엔진보다 적으면(이미 팔렸음) 줄어든 만큼을 현재가로 정리한다.
        - 결과 불명: ORDER_VERIFY_DELAY_SEC 뒤 잔고를 다시 보고 체결이 보이면 확정, 아니면 `_enter_unresolved` 로
          엔진 pending 을 그대로 둔 채 이후 틱에서 잔고·미체결로 다시 확인한다(`_check_unresolved`).

        Args:
            decision: 실패 응답을 받은 결정.
            price: 결정 시 현재가.
            ts: 틱 시각(epoch 초).
            pre_qty: 주문 전 보유수량 (매수는 방금 조회, 매도는 마지막으로 확인한 수량, 모르면 None).
            uncertain: 주문이 접수됐을 수 있는지 (실행기 결과의 ``attrs["uncertain"]``).
        """
        eng = self.scalper
        assert eng is not None
        is_buy = decision.action == "BUY"
        side = "매수" if is_buy else "매도"
        if not uncertain:
            wait, why = (10, "매수 주문 실패 후 대기") if is_buy else (2, "매도 재시도 대기")
            eng.order_failed(ts, retry_after_sec=wait, reason=why)
            if not is_buy:  # 이미 팔렸으면(직접 매도 등) 거부가 반복되지 않게 줄여 둔다
                post = self.executor.position_manager.fresh_holding_quantity(self.stock_code)
                if post is not None:
                    self._last_known_qty = post
                    if eng.position is not None and post < eng.position.qty and eng.reconcile(post, price, ts):
                        self._persist()
                        _save_pnl_today()
            BOT_STATE.add_event("order", f"초단타 {side} 실패 {self.stock_name} {decision.qty}주 - {decision.reason}",
                                code=self.stock_code, ok=False)
            return
        kind = eng.pending or ("BUY" if is_buy else "SELL")
        time.sleep(ORDER_VERIFY_DELAY_SEC)
        post = self.executor.position_manager.fresh_holding_quantity(self.stock_code)
        filled = _filled_qty(is_buy, self._base_qty(is_buy, pre_qty), post, decision.qty)
        if filled:
            logger.warning("초단타 %s 응답은 실패였지만 잔고로 체결 확인: %s %d주", side, self.stock_name, filled)
            self._last_known_qty = post
            self._settle_fill(decision, price, ts, filled)
            return
        self._enter_unresolved(decision, kind, pre_qty, price, ts)

    def _base_qty(self, is_buy: bool, pre_qty: Optional[int]) -> Optional[int]:
        """결과 확인 기준 보유 수량: 주문 전 수량, 매도에서 모르면 엔진 수량(다른 보유가 없다고 보고)."""
        if pre_qty is not None or is_buy:
            return pre_qty
        eng = self.scalper
        return eng.position.qty if eng is not None and eng.position is not None else None

    def _settle_fill(self, decision: ScalpDecision, price: int, ts: float, filled: int) -> None:
        """응답 없던 주문이 잔고로 filled 주 체결로 확인됐다: 엔진에 알리고 기록한다 (매도 일부 체결은 남은 수량을 다시 판다)."""
        eng = self.scalper
        assert eng is not None
        note = " (응답 없음, 잔고로 체결 확인)"
        if decision.action == "BUY" or eng.position is None or filled >= eng.position.qty:
            self._scalp_order_filled(dataclasses.replace(decision, qty=filled), price, ts, note=note)
            return
        rest = eng.position.qty - filled
        eng.order_failed(ts, retry_after_sec=2, reason="매도 일부 체결 - 남은 수량 재시도")
        eng.reconcile(rest, price, ts)
        BOT_STATE.add_event("order", f"초단타 매도 일부 체결 {self.stock_name} {filled}/{decision.qty}주 @ {price:,}원"
                            f"{note} - 남은 {rest}주 다시 매도", code=self.stock_code, ok=False)
        self._persist()
        _save_pnl_today()

    def _enter_unresolved(self, decision: ScalpDecision, kind: str, pre_qty: Optional[int], price: int, ts: float) -> None:
        """결과 불명 주문을 기록하고 엔진 pending 을 그대로 둔다 (이 종목은 확정될 때까지 새 주문 없음)."""
        side = "매수" if decision.action == "BUY" else "매도"
        self._unresolved = UnresolvedOrder(decision, kind, pre_qty, price, ts, next_check=ts + UNRESOLVED_CHECK_SEC)
        logger.warning("초단타 %s 결과 확인 중: %s %d주 - 응답이 없어 잔고·미체결로 확인합니다", side, self.stock_name,
                       decision.qty)
        BOT_STATE.add_event("order", f"초단타 {side} 결과 확인 중 {self.stock_name} {decision.qty}주 - 응답이 없어 "
                            "잔고·미체결로 확인합니다 (그동안 이 종목 주문 보류)", code=self.stock_code, ok=False)
        self._persist()

    def _resolve(self) -> None:
        """결과 불명 상태를 끝낸다 (경고 칩 정리)."""
        self._unresolved = None
        BOT_STATE.clear_alert(f"unresolved:{self.stock_code}")

    def _check_unresolved(self, ts: float) -> None:
        """결과 불명 주문을 UNRESOLVED_CHECK_SEC 마다 잔고로 다시 확인한다 (워커 스레드, 블로킹 KIS 호출).

        체결이 보이면 확정. 잔고가 그대로면 UNRESOLVED_SETTLE_SEC 이 지난 뒤 미체결 조회로 이 종목 주문이 없을 때만
        '체결 안 됨'으로 놓아준다(VI 등으로 걸려 있는 주문을 놓아주면 나중에 두 배가 된다). UNRESOLVED_ALERT_SEC 넘게
        모르면 오류 이벤트·경고 칩을 한 번 남긴다.

        Args:
            ts: 틱 시각(epoch 초).
        """
        u = self._unresolved
        eng = self.scalper
        assert u is not None and eng is not None
        if ts < u.next_check:
            return
        u.next_check = ts + UNRESOLVED_CHECK_SEC
        is_buy = u.decision.action == "BUY"
        side = "매수" if is_buy else "매도"
        age = ts - u.ts
        post = self.executor.position_manager.fresh_holding_quantity(self.stock_code)
        if post is not None:
            filled = _filled_qty(is_buy, self._base_qty(is_buy, u.pre_qty), post, u.decision.qty)
            if filled:
                self._resolve()
                self._last_known_qty = post
                self._settle_fill(u.decision, u.price, u.ts, filled)
                return
            u.no_change += 1
            if u.no_change >= 2 and age >= UNRESOLVED_SETTLE_SEC:
                orders, ok = data_fetcher.get_pending_orders(self.executor.env_dv)
                open_here = ok and not orders.empty and "stock_code" in orders and \
                    bool((orders["stock_code"].astype(str) == self.stock_code).any())
                if ok and not open_here:
                    self._resolve()
                    self._last_known_qty = post
                    eng.order_failed(ts, retry_after_sec=10 if is_buy else 2, reason=f"{side} 미체결 확인 후 대기")
                    BOT_STATE.add_event("order", f"초단타 {side} 미체결 확인 {self.stock_name} {u.decision.qty}주 - "
                                        "체결되지 않아 다시 판단합니다", code=self.stock_code, ok=False)
                    self._persist()
                    return
        if age >= UNRESOLVED_ALERT_SEC and not u.alerted:
            u.alerted = True
            msg = (f"주문 결과 확인 안 됨 {self.stock_name} {side} {u.decision.qty}주 ({age:.0f}초) - 그동안 이 종목 "
                   "주문을 보류합니다. 계좌·미체결을 직접 확인하세요")
            logger.error(msg)
            BOT_STATE.add_event("error", msg, code=self.stock_code)
            BOT_STATE.set_alert(f"unresolved:{self.stock_code}", "critical", msg)

    def _persist(self) -> None:
        """이 종목의 엔진 포지션·결과 불명 주문을 저장 파일에 옮겨 적는다 (세션 밖·스윙이면 아무것도 안 함)."""
        store, eng = _position_store, self.scalper
        if store is None or eng is None:
            return
        store.set_code(self.stock_code, position_to_dict(eng.position) if eng.position else None,
                       self._unresolved.to_dict() if self._unresolved else None)

    def _retry_sync(self, ts: float) -> None:
        """세션 시작 대조가 실패한 종목: HOLDINGS_SYNC_TICK_SEC 마다 이 종목 보유를 다시 조회해 대조한다."""
        if ts < self._next_sync_ts:
            return
        self._next_sync_ts = ts + HOLDINGS_SYNC_TICK_SEC
        held = self.executor.position_manager.fresh_holding_quantity(self.stock_code)
        if held is not None:
            self._apply_account_holdings(held)

    def _apply_account_holdings(self, held: int) -> None:
        """세션 시작 대조: 저장된 봇 포지션·결과 불명 주문을 계좌 보유(held)와 맞춰 엔진에 되돌린다.

        - 결과 불명 매수: 주문 전 수량보다 늘었으면 체결로 확정(원래 주문가·시각), 아니면 버린다.
        - 결과 불명 매도: 줄었으면 체결로 기록(주문가 기준 추정 손익), 아니면 포지션을 그대로 둔다.
        - 저장된 포지션: 계좌에 있으면 min(저장 수량, 보유) 을 원래 진입가·시각·청산 폭으로 이어서 관리
          (전날 것은 보유시간 초과로 곧 정리), 계좌에 없으면 지운다(직접 매도·킬 스위치).
        - 그 밖의 보유는 봇 기록에 없는 것(사용자 매수)이라 알리기만 하고 건드리지 않는다.

        Args:
            held: 성공한 잔고 조회의 이 종목 보유 수량.
        """
        eng, store = self.scalper, _position_store
        self._last_known_qty = held
        self._needs_sync = False
        if eng is None or store is None:
            return
        pos: Optional[Position] = None
        saved = store.positions.get(self.stock_code)
        if saved:
            try:
                pos = position_from_dict(saved)
            except (TypeError, ValueError) as e:
                logger.error("저장된 봇 포지션을 읽지 못해 버립니다 (%s): %s - 계좌를 직접 확인하세요", self.stock_name, e)
        u = store.unresolved.get(self.stock_code)
        if u:
            pos = self._settle_saved_order(u, pos, held)
        if pos is not None:
            if held <= 0:
                BOT_STATE.add_event("system", f"저장된 봇 포지션 {self.stock_name} {pos.qty}주가 계좌에 없어 지웁니다 "
                                    "(직접 매도·킬 스위치 등)", code=self.stock_code)
                pos = None
            else:
                pos.qty = min(pos.qty, held)
                eng.restore_position(pos)
                BOT_STATE.add_event("system", f"저장된 봇 포지션 이어서 관리: {self.stock_name} {pos.qty}주 @ "
                                    f"{pos.entry:,.0f}원", code=self.stock_code)
        extra = held - (eng.position.qty if eng.position else 0)
        if extra > 0:
            BOT_STATE.add_event("system", f"봇 관리 밖 보유: {self.stock_name} {extra}주 (건드리지 않음)",
                                code=self.stock_code)
        self._persist()

    def _settle_saved_order(self, u: Dict[str, Any], pos: Optional[Position], held: int) -> Optional[Position]:
        """저장된 결과 불명 주문을 지금 보유(held)로 확정하고 그 결과 포지션을 돌려준다 (`_apply_account_holdings`)."""
        eng = self.scalper
        assert eng is not None
        is_buy = u.get("side") == "BUY"
        qty, price = int(u.get("qty") or 0), float(u.get("price") or 0)
        ts0 = float(u.get("ts") or time.time())
        pre = u.get("pre_qty")
        base = pre if pre is not None else (None if is_buy else (pos.qty if pos else None))
        filled = _filled_qty(is_buy, base, held, qty) or 0
        side = "매수" if is_buy else "매도"
        if filled and price > 0 and is_buy:
            if pos is not None:
                eng.restore_position(pos)
            eng.confirm_buy(filled, price, ts0)  # 보유 중이면 추가매수로 합친다
            pos = eng.position
            eng.position = None  # 아래 공통 경로가 계좌 수량과 맞춰 되돌린다
            msg = f"결과 확인 안 된 매수를 잔고로 체결 확인: {self.stock_name} {filled}주 @ {price:,.0f}원"
        elif filled and price > 0 and pos is not None:
            eng.restore_position(pos)
            if filled >= pos.qty:
                eng.confirm_sell(price, ts0, f"{u.get('reason', '')} (응답 없음, 다음 세션 잔고로 체결 확인)")
            else:
                eng.reconcile(pos.qty - filled, price, ts0)
            pos, eng.position = eng.position, None
            msg = f"결과 확인 안 된 매도를 잔고로 체결 확인: {self.stock_name} {filled}주 @ {price:,.0f}원"
        else:
            msg = f"결과 확인 안 된 {side} 주문은 체결되지 않았습니다: {self.stock_name} {qty}주"
        BOT_STATE.add_event("system", msg, code=self.stock_code)
        return pos

    def on_tick(self, current_price: int, orderbook: Optional[Dict[str, Any]] = None) -> None:
        """가격 갱신 1건 처리 (동기, 워커 스레드)

        `send_json` 이 `asyncio.to_thread` 로 부른다. 블로킹 KIS 호출(잔고·주문 등)을 해도 되지만
        공유 상태는 잠금으로 보호해야 한다. 순서: 상태·틱 기록 → 킬 스위치 → 전략 분기
        (scalp: `_on_tick_scalp`, swing_rsi: 시그널 → 한도 → 검토 → 상한 → 매수가능 → 주문).

        Args:
            current_price: 현재가.
            orderbook: 폴링 payload 의 data dict (호가·잔량·fetch_ms). 없으면 None.
        """
        BOT_STATE.update_stock(self.stock_code, price=current_price, buys_today=self._buys_today(),
                               last_tick=datetime.now().isoformat(timespec="seconds"),
                               fetch_ms=(orderbook or {}).get("fetch_ms"))
        record_tick(self.stock_code, current_price, orderbook)
        # 0) 킬 스위치 우선 점검 - 발동되면 이후 매수 로직은 건너뜀
        if self.kill_switch.check():
            return

        if self.scalper is not None:
            self._on_tick_scalp(current_price, orderbook or {})
            return

        # 1) 연속 매수 방지 (최소 간격 미경과 시 건너뜀)
        now_ts = time.monotonic()
        if now_ts - self._last_order_ts < MIN_ORDER_INTERVAL_SEC:
            return

        try:
            signal = generate_signal(self.stock_code, self.stock_name, current_price)
        except Exception:
            logger.exception("시그널 판단 에러 (%s)", self.stock_code)
            return

        if signal is None or signal.action != Action.BUY:
            return

        # 매수 한도: 종목당 하루 횟수 + 종목 비중
        if self._buys_today() >= MAX_BUYS_PER_STOCK_PER_DAY:
            logger.info("일일 매수 한도(%d회) 도달 - 매수 생략: %s", MAX_BUYS_PER_STOCK_PER_DAY, self.stock_name)
            self._last_order_ts = now_ts
            return
        if self._exceeds_position_limit(current_price, signal.quantity or 1):
            self._last_order_ts = now_ts
            return

        # AI 검토 (거절 시 REVIEW_COOLDOWN_SEC 동안 같은 종목 재검토 안 함 - API 비용 절감)
        if now_ts < self._next_review_ts:
            return
        reviewed = self._review(signal, current_price, orderbook)
        if reviewed is None:
            self._next_review_ts = now_ts + REVIEW_COOLDOWN_SEC
            return
        signal = reviewed

        # 1회 주문 금액 상한 (실전 기본 10만원)
        if cap_order_qty(signal.quantity or 1, current_price) < (signal.quantity or 1):
            logger.warning("1회 주문 상한(%s원) 초과 - 주문 생략: %s", f"{MAX_ORDER_AMOUNT:,}", self.stock_name)
            self._last_order_ts = now_ts
            return

        # 매수 가능 수량 사전 확인 (잔고 부족 시 주문 생략)
        buyable = data_fetcher.get_buyable_amount(self.stock_code, current_price, self.executor.env_dv)
        if buyable.get("quantity", 0) < (signal.quantity or 1):
            logger.warning("매수 가능 수량 부족 - 주문 생략: %s", self.stock_name)
            self._last_order_ts = now_ts  # 잔고 부족 시에도 잠시 대기 (API 호출 절약)
            return

        logger.info("매수 시그널 발생: %s(%s) @ %s원", self.stock_name, self.stock_code, f"{current_price:,}")

        result_df = self.executor.execute_signal(signal)
        self._last_order_ts = now_ts
        self._buy_count += 1  # 실패한 주문도 횟수에 포함 (반복 실패 주문 방지)
        ok = not result_df.empty
        order_no = str(result_df.iloc[0].get("ODNO", "")) if ok else ""
        BOT_STATE.update_stock(self.stock_code, buys_today=self._buy_count, last_order={
            "ts": datetime.now().isoformat(timespec="seconds"), "side": "BUY", "qty": signal.quantity,
            "price": current_price, "ok": ok, "order_no": order_no})
        BOT_STATE.add_event("order", f"{'매수 접수' if ok else '매수 실패'} {self.stock_name} "
                            f"{signal.quantity}주 @ {current_price:,}원", code=self.stock_code, ok=ok)

        if ok:
            logger.info("매수 주문 접수: %s(%s) %d주 @ %s원 - %s (주문번호 %s)", self.stock_name, self.stock_code,
                        signal.quantity, f"{current_price:,}", signal.reason, order_no or "N/A")


# =============================================================================
# 메인 루프
# =============================================================================

def _auth_fail_message(fail: Optional[Dict[str, Any]], tries: int) -> str:
    """토큰 발급 실패 원인 → 봇 정지 메시지 (원인에 맞는 확인 사항).

    Args:
        fail: ``ka.auth_failure()`` 결과 (None 이면 원인 모름).
        tries: 지금까지 시도한 횟수.

    Returns:
        SystemExit·이벤트에 쓸 한 줄.
    """
    kind = (fail or {}).get("kind")
    detail = (fail or {}).get("detail", "")
    again = f" - {tries}번 시도해도 실패" if tries > 1 else ""
    if kind == "network":
        return f"KIS 인증 실패 - KIS 서버에 연결하지 못했습니다({detail}){again}. PC 인터넷 연결을 확인하세요"
    if kind == "http" and (fail or {}).get("transient"):
        return f"KIS 인증 실패 - KIS 서버가 토큰 발급을 잠시 거부했습니다({detail}){again}. 잠시 뒤 다시 시작하세요"
    if kind == "http":
        return f"KIS 인증 실패 ({detail}) - config/kis_devlp.yaml 의 앱키/시크릿을 확인하세요"
    suffix = f" ({detail})" if detail else ""
    return f"KIS 인증 실패{suffix} - config/kis_devlp.yaml 의 앱키/시크릿·계좌 설정을 확인하세요"


async def _auth_with_retry(svr: str, stop_event: asyncio.Event) -> bool:
    """봇 시작 토큰 발급. 일시 장애면 AUTH_START_RETRY_SEC 간격으로 최대 AUTH_START_RETRIES 번 다시 시도한다.

    앱키·시크릿 거부처럼 다시 해도 같은 실패는 바로 멈춘다. 대기 중 상태 문구에 원인과 남은 횟수를 보인다.

    Args:
        svr: 'prod' 또는 'vps'.
        stop_event: 정지 요청 이벤트 (대기 중 정지되면 False).

    Returns:
        인증 성공 True, 대기 중 정지 요청 False.

    Raises:
        SystemExit: 다시 시도할 수 없는 실패이거나 재시도를 다 쓴 경우 (원인에 맞는 메시지).
    """
    tries = 0
    while True:
        tries += 1
        if await asyncio.to_thread(ka.auth, svr):
            if tries > 1:
                BOT_STATE.add_event("system", f"KIS 인증 성공 ({tries}번째 시도)")
            return True
        fail = ka.auth_failure()
        if not (fail and fail.get("transient")) or tries > AUTH_START_RETRIES:
            BOT_STATE.set_status("error", "KIS 인증 실패")
            raise SystemExit(_auth_fail_message(fail, tries))
        note = (f"KIS 인증 실패({fail.get('detail', '')}) - {AUTH_START_RETRY_SEC}초 뒤 다시 시도 "
                f"{tries}/{AUTH_START_RETRIES}")
        logger.warning(note)
        BOT_STATE.set_status("starting", note)
        if tries == 1:  # 이벤트는 첫 실패만 (재시도마다 쌓지 않음)
            BOT_STATE.add_event("system", note)
        if await _sleep_or_stop(stop_event, AUTH_START_RETRY_SEC):
            return False


async def _sleep_or_stop(stop_event: asyncio.Event, seconds: float) -> bool:
    """seconds 동안 대기. 그 사이 stop_event 가 set 되면 True

    Args:
        stop_event: 정지 요청 이벤트.
        seconds: 최대 대기 초.

    Returns:
        정지 요청으로 깨어났으면 True, 시간이 다 됐으면 False.
    """
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=seconds)
        return True
    except asyncio.TimeoutError:
        return False


def _open_settle_wait(now: Optional[datetime] = None) -> float:
    """장 시작 직후 시세가 안정될 때까지 남은 초 (09:00 ~ 09:00 + OPEN_SETTLE_SEC 사이에서만 양수).

    Args:
        now: 기준 시각 (기본 현재).

    Returns:
        남은 초. 장 시작 전이거나 안정 시간이 지났으면 0.
    """
    now = now or datetime.now()
    elapsed = (now - datetime.combine(now.date(), MARKET_OPEN)).total_seconds()
    return OPEN_SETTLE_SEC - elapsed if 0 <= elapsed < OPEN_SETTLE_SEC else 0.0


async def wait_until_market_open(stop_event: Optional[asyncio.Event] = None) -> bool:
    """장 시작까지 대기하고, 장 시작 직후면 시세가 안정될 때까지(OPEN_SETTLE_SEC) 더 기다린다. 정지 요청 시 False

    장 여부 판단(휴장일 조회 가능)은 to_thread 로, 30초 간격으로 다시 본다.

    Args:
        stop_event: 정지 요청 이벤트 (None 이면 정지 없이 기다림).

    Returns:
        장이 열리면 True, 정지 요청이면 False.
    """
    stop_event = stop_event or asyncio.Event()
    logged = False
    while not await asyncio.to_thread(is_market_open):
        if not logged:
            logger.info("장 시작 전 대기 중... (%s)", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            logged = True
        if await _sleep_or_stop(stop_event, 30):
            return False
    settle = _open_settle_wait()
    if settle > 0:
        logger.info("장 시작 직후 시세 안정 대기 %.0f초 (전일 값이 남은 현재가·시가로 시작하지 않게)", settle)
        if await _sleep_or_stop(stop_event, settle):
            return False
    return True


_active_kill_switch: Optional[KillSwitch] = None
# 지금(마지막) 세션의 날짜 - 자산배분 세션이 장 시작 때 정한다. run_bot 은 마감 뒤 이 날짜가 지나기를 기다린다
# (밤새 PC 대기 뒤 다음 날 아침에 끝난 세션이면 그날 세션을 건너뛰지 않게). 없으면(초단타 등) 세션이 끝난 날짜
_session_day: Optional[date] = None


def get_active_kill_switch() -> Optional[KillSwitch]:
    """운영 중인 세션의 킬 스위치 (대시보드 수동 발동용)

    Returns:
        장중 세션의 KillSwitch, 세션 밖(장 대기·종료 후)이면 None.
    """
    return _active_kill_switch


async def _wait_inflight(clients: Iterable["SignalClient"]) -> None:
    """폴링을 멈춘 뒤 워커 스레드에서 처리 중인 틱(주문·체결 확인)이 끝나기를 기다린다.
    이걸 안 하면 정지 직후 체결된 매수가 '남은 포지션' 알림에서 빠지고 엔진째 버려진다.

    Args:
        clients: 세션의 클라이언트들 (`_inflight` future 를 모은다). 최대 INFLIGHT_WAIT_SEC 대기.
    """
    pending = [c._inflight for c in clients if c._inflight is not None and not c._inflight.done()]
    if not pending:
        return
    logger.info("처리 중인 틱 %d건 대기 (최대 %d초)", len(pending), INFLIGHT_WAIT_SEC)
    done, still = await asyncio.wait(pending, timeout=INFLIGHT_WAIT_SEC)
    for f in done:
        if not f.cancelled() and f.exception() is not None:  # 결과를 꺼내 'never retrieved' 경고 방지
            logger.error("세션 종료 중 틱 처리 예외", exc_info=f.exception())
    if still:
        logger.warning("틱 처리 %d건이 %d초 안에 끝나지 않았습니다 - 계좌를 확인하세요", len(still), INFLIGHT_WAIT_SEC)


async def run_session(stop_event: asyncio.Event) -> str:
    """
    하루 매매 세션 1회 (장 시작 대기 → 계좌 보유 대조 → 구독 → 장 마감/킬 스위치/정지 요청까지).

    시작: 봇 포지션 저장 파일을 열어 그날 킬 스위치 기준·실현손익을 이어 받고(`_open_position_store`), 구독 전에
    계좌 보유와 대조해 저장된 봇 포지션·결과 불명 주문을 엔진에 되돌린다(`_sync_holdings_at_start`).
    장중에는 세션 루프도 킬 스위치를 점검한다(시세가 끊겨 틱이 없을 때도). 뉴스 스탠스는 초단타·스윙 세션이 읽지 않는다
    (자산배분 세션 전용 - 2026-10-29).
    정리(finally)는 구독 해제 → 폴링 중지 → 처리 중 틱 대기 → 남은 포지션 보고 순이다. 정지 대기 시간이 넘어 이
    작업이 취소돼도 정리는 끝까지 하고 취소를 다시 올린다. 남은 초단타 포지션은 자동 청산하지 않고 저장해 두며
    다음 세션 시작 때 이어서 관리한다.

    Args:
        stop_event: 정지 요청 이벤트 (대시보드/CLI).

    Returns:
        "market_closed" | "kill_switch" | "stopped"
    """
    global _active_kill_switch, _position_store
    if STRATEGY == "alloc":  # 자산배분은 호가 폴링·초단타 엔진 없이 하루 일정으로 (runtime/alloc_runner.py)
        return await _run_session_alloc(stop_event)
    KILL_SWITCH_EVENT.clear()
    executor = OrderExecutor(env_dv=ENV_DV)
    kill_switch = KillSwitch(executor)
    reviewer = create_reviewer()
    decision_logger = DecisionLogger(REVIEW_LOG_PATH)
    watchlist = dict(WATCHLIST)
    BOT_STATE.set_session(ENV_DV, reviewer.name, watchlist, STRATEGY)
    await asyncio.to_thread(_open_position_store, kill_switch)
    logger.info("전략: %s | 시그널 검토기: %s (로그 %s)", STRATEGY, reviewer.name, REVIEW_LOG_PATH)
    is_real = data_fetcher.is_real_env(ENV_DV)
    logger.info("주문·체결 조회 TR_ID: %s %s/%s, %s (.env KIS_NEW_TR_IDS)",
                "새" if kis_tr.use_new_tr_ids(is_real) else "예전", kis_tr.order_tr(True, is_real),
                kis_tr.order_tr(False, is_real), kis_tr.daily_ccld_tr(is_real))
    if STRATEGY == "scalp":
        logger.info("초단타 파라미터: %s", SCALP_PARAMS.to_dict())
    global _tick_writer, _shadow_writer
    # 틱·섀도 기록은 파라미터 재조정의 근거라 운영 로그 보관 기간으로 지우지 않는다 (DATA_RETENTION_DAYS)
    _tick_writer = DailyJsonlWriter(resolve_log_dir(), "ticks", data_retention_days()) if RECORD_TICKS else None
    _shadow_writer = (DailyJsonlWriter(resolve_log_dir(), "shadow", data_retention_days())
                      if STRATEGY == "scalp" else None)
    await asyncio.to_thread(compress_old_files, resolve_log_dir(), "ticks", TICK_COMPRESS_DAYS)
    ws_manager = get_ws_manager(env_dv=ENV_DV)
    ws_manager.poll_interval = POLL_INTERVAL_SEC

    BOT_STATE.set_status("waiting_market")
    if not await wait_until_market_open(stop_event):
        _position_store = None
        return "stopped"

    _active_kill_switch = kill_switch
    mode = "실전" if data_fetcher.is_real_env(ENV_DV) else "모의"
    await ws_manager.start()
    BOT_STATE.set_status("running")
    BOT_STATE.add_event("system", f"세션 시작 ({mode})")
    logger.info("자동매매 봇 시작 (%s)", mode)

    clients: Dict[str, SignalClient] = {}
    pause_watch: Optional["asyncio.Task[None]"] = None
    reason = "market_closed"
    ovn_runner: Optional["overnight.OvernightRunner"] = None
    ovn_task: Optional["asyncio.Task[str]"] = None
    try:
        keep_awake(True)  # 장중에는 노트북이 대기로 들어가 네트워크가 끊기지 않게 (finally 에서 되돌림)
        for stock_code, stock_name in watchlist.items():
            client = SignalClient(stock_code, stock_name, executor, kill_switch, reviewer, decision_logger)
            clients[stock_code] = client
            _active_clients[stock_code] = client
        start_held: Optional[Dict[str, int]] = None
        if STRATEGY == "scalp":  # 구독(=틱 처리) 전에: 저장된 봇 포지션 위에 겹쳐 사지 않게
            start_held = await asyncio.to_thread(_sync_holdings_at_start, list(clients.values()))
            # 오버나잇(남은 현금으로 밤 보유, 기본 꺼짐): 아침 매도부터라 구독 전에 시작 (스펙 §1)
            ovn_runner = await asyncio.to_thread(_overnight_runner, executor, watchlist)
            if ovn_runner is not None:
                ovn_task = asyncio.create_task(overnight.run_overnight(
                    ovn_runner, stop_event, KILL_SWITCH_EVENT, now=_alloc_clock, refresh=_overnight_refresh))
        if ovn_runner is None:  # 오버나잇을 쓰지 않는 세션 - 지난 기록의 보유가 남았으면 알린다 (상태 파일 + 시작 잔고)
            await asyncio.to_thread(_overnight_leftover_warning, start_held)
        for stock_code, client in clients.items():
            if client.scalper is not None:
                await asyncio.to_thread(warm_up_scalper, client)
            await ws_manager.subscribe_orderbook(stock_code, client)
            logger.info("구독 시작: %s(%s)", client.stock_name, stock_code)
        if PAIRS:
            shown = {a: b for a, b in PAIRS.items() if a < b}
            logger.info("짝 종목(동시 보유 금지): %s", ", ".join(f"{watchlist.get(a, a)} ↔ {watchlist.get(b, b)}"
                                                           for a, b in shown.items()))

        net_down, on_battery = False, None
        pause_watch = session_watch.start_pause_watch()  # PC 대기 등 정지 감지 - 이 루프(KIS 조회를 기다림)와 따로 1초마다
        while await asyncio.to_thread(is_market_open):
            if KILL_SWITCH_EVENT.is_set():
                break
            if stop_event.is_set():
                reason = "stopped"
                break
            # 시세가 끊겨 틱이 오지 않아도 계좌 손실률은 점검한다 (조회 간격은 KillSwitch 가 지킨다)
            await asyncio.to_thread(kill_switch.check)
            if STRATEGY == "scalp":  # 기준 종목 전일 종가를 아침에 못 받았으면 다시 (시장 스탠스, 60초 간격)
                await _retry_stance_anchor(time.monotonic())
            net_down = session_watch.watch_network(net_down, ka.net_status())  # 연결 끊김·복구 → 칩·이벤트
            on_battery = session_watch.watch_power(on_battery, power_status())  # 배터리 전환 → 칩·이벤트
            await _sleep_or_stop(stop_event, 2)
        if KILL_SWITCH_EVENT.is_set():
            reason = "kill_switch"
        logger.info("세션 종료: %s", reason)
    finally:
        _active_kill_switch = None
        keep_awake(False)
        session_watch.stop_pause_watch(pause_watch)
        BOT_STATE.clear_alert("network")  # 세션 밖에서는 연결·전원 상태를 보지 않는다
        BOT_STATE.clear_alert("power")
        BOT_STATE.set_status("stopping")
        cancelled: Optional[asyncio.CancelledError] = None
        if ovn_runner is not None:  # 대기를 바로 깨우고 새 라운드·매수 주문을 내지 않게 (기다리는 것은 폴링을 멈춘 뒤)
            ovn_runner.stop()
        try:
            for stock_code, client in clients.items():
                await ws_manager.unsubscribe_orderbook(stock_code, client)
            await ws_manager.stop()
            await _wait_inflight(clients.values())
        except asyncio.CancelledError as e:  # 정지 대기 시간을 넘김 - 아래 정리(남은 포지션 보고)는 끝까지 한다
            cancelled = e
            logger.warning("세션 정리 중 취소됨 - 처리 중 틱을 더 기다리지 않고 정리를 마칩니다")
        if ovn_runner is not None and ovn_task is not None:  # 진행 중인 오버나잇 라운드(주문·체결 확인)를 마무리
            try:
                await _stop_overnight(ovn_runner, ovn_task)
            except asyncio.CancelledError as e:
                cancelled = cancelled or e
                logger.warning("오버나잇 작업 정리 중 취소됨 - 오버나잇 종목 주문·보유를 계좌에서 확인하세요")
        _active_clients.clear()
        for client in clients.values():  # 처리 중 틱이 끝난 뒤 (가상 포지션 정리)
            try:
                client.close_shadow()
            except Exception:
                logger.exception("섀도 매매 정리 예외 (%s)", client.stock_code)
        if _tick_writer is not None:
            _tick_writer.close()
            _tick_writer = None
        if _shadow_writer is not None:
            _shadow_writer.close()
            _shadow_writer = None
        if ovn_runner is not None and ovn_runner.writer is not None:
            ovn_runner.writer.close()
        # 폴링을 멈춘 뒤 집계 (그 전이면 처리 중이던 틱의 매수가 빠진다)
        try:
            await asyncio.to_thread(_report_leftovers, list(clients.values()))
        except Exception:
            logger.exception("세션 종료 남은 포지션 확인 실패 - 계좌를 직접 확인하세요")
        if reason in ("market_closed", "kill_switch") and cancelled is None:
            try:  # 체결 대조·보고서 - '세션 종료'는 이것까지 끝났다는 표시라 그 뒤에 남긴다
                await asyncio.to_thread(close_of_day)
            except Exception:
                logger.exception("장 마감 정리(체결 내역·보고서) 실패")
        BOT_STATE.add_event("system", f"세션 종료 ({reason})")
        _position_store = None
        if cancelled is not None:
            raise cancelled
    return reason


def _alloc_broker_factory(executor: OrderExecutor) -> "alloc_runner.KisAllocBroker":
    """자산배분 KIS 브로커 (계좌 공용 실행기 - 킬 스위치와 halt_buys 공유). 테스트는 가짜로 바꾼다."""
    return alloc_runner.KisAllocBroker(ENV_DV, executor)


def _alloc_clock() -> datetime:
    """자산배분 세션 시계 (테스트가 바꾼다 - time.time 전역을 바꾸면 asyncio 시계가 멈춘다)."""
    return datetime.now()


def _overnight_broker_factory(executor: OrderExecutor) -> "alloc_runner.KisAllocBroker":
    """오버나잇 KIS 브로커 (계좌 공용 실행기 - 킬 스위치·halt_buys 공유, 주문 사유 '오버나잇'). 테스트는 가짜로 바꾼다."""
    return alloc_runner.KisAllocBroker(ENV_DV, executor, reason="오버나잇")


def _overnight_runner(executor: OrderExecutor, watchlist: Mapping[str, str]) -> Optional["overnight.OvernightRunner"]:
    """초단타 세션에 붙일 오버나잇 실행기 (블로킹 - 상태 파일을 읽으므로 to_thread).

    Args:
        executor: 세션 공용 주문 실행기.
        watchlist: 이번 세션 관심종목.

    Returns:
        실행기. 꺼짐·초단타가 아님·종목 없음이면 None. 오버나잇 종목이나 상태 파일에 기록된 종목(아침에 같이 판다)이
        관심종목과 겹치면 오류 이벤트 뒤 None - 두 매매가 잔고 전후 비교로 체결을 확인해 섞인다 (설정 검사가 막지만
        지난 기록은 설정 밖이라 세션에서 한 번 더).
    """
    limits = OVERNIGHT_LIMITS
    if not OVERNIGHT_ENABLED or STRATEGY != "scalp" or not limits.codes:
        return None
    state = overnight.OvernightState().load()
    overlap = sorted((set(limits.codes) | set(state.codes())) & set(watchlist))
    if overlap:
        BOT_STATE.add_event("error", f"오버나잇 종목이 관심종목과 겹쳐 이번 세션은 오버나잇을 쓰지 않습니다: {', '.join(overlap)}")
        return None
    writer = DailyJsonlWriter(resolve_log_dir(), "overnight", data_retention_days())
    return overnight.OvernightRunner(_overnight_broker_factory(executor), limits, state, writer=writer, now=_alloc_clock,
                                     names=_etf_names())


def _etf_names() -> Dict[str, str]:
    """관심종목 후보 ETF 이름 {코드: 이름} - 오버나잇 실행기가 ETF 호가 단위·화면 이름으로 쓴다."""
    return {item.code: item.name for item in universe.ETF_CATALOG}


def _overnight_leftover_warning(held: Optional[Mapping[str, int]] = None) -> None:
    """오버나잇을 쓰지 않는 세션 시작 때 지난 기록의 보유가 남아 있으면 알린다 (상태 파일, KIS 호출 없음).

    오버나잇을 끄거나 전략을 바꾸면 아침 매도가 돌지 않아 보유가 그대로 남는다 - 다시 켜면 다음 아침에 판다.
    시작 잔고(`held`)를 받았으면 계좌에 없는 기록(직접 팔았거나 킬 스위치)은 지운다 - 손으로 판 뒤에도 매 세션
    같은 경고가 뜨거나 상태 파일을 지우게 되지 않게 (파일에는 누적 손익·낙폭 정지도 있다).
    깨진 상태 파일은 모르므로 조용히 넘어간다 (오버나잇을 켠 세션이 따로 알린다).

    Args:
        held: 세션 시작 계좌 보유 {코드: 주} (조회 실패·초단타가 아닌 세션이면 None - 기록만 보고 알린다).
    """
    state = overnight.OvernightState().load()
    if state.broken or not state.codes():
        return
    names = {**_etf_names(), **overnight.OVERNIGHT_NAMES}
    if held is not None:
        for c in state.codes():
            if held.get(c, 0) <= 0:
                BOT_STATE.add_event("system", f"오버나잇 기록 정리: {names.get(c, c)} {state.qty[c]}주는 계좌에 없어 기록만 "
                                              "지웁니다 (손익 모름)")
                state.forget(c)
        if not state.codes():
            return
    text = ", ".join(f"{names.get(c, c)} {state.qty[c]}주" for c in state.codes())
    BOT_STATE.add_event("system", f"오버나잇을 쓰지 않는 세션인데 지난 기록의 보유가 남아 있습니다: {text} - 오버나잇을 다시 "
                                  "켜면 다음 아침에 팔고, 아니면 직접 파세요 (판 뒤 다음 초단타 세션이 기록을 지웁니다 - "
                                  "상태 파일은 지우지 마세요)", notify=True)


def _overnight_refresh(runner: "overnight.OvernightRunner") -> None:
    """대시보드 설정 변경(예산·낙폭 한도·dry run·1회 주문 상한)을 다음 판단부터 반영 - 종목은 세션 시작 때 값 그대로.

    세션 중에 오버나잇을 끄거나 전략을 바꾸면 그날 매수를 하지 않는다(`enabled`) - 다음 세션이 오버나잇을 쓰지 않으면
    아침 매도가 돌지 않아 밤 보유가 그대로 남는다. 아침 매도는 계속한다.
    """
    runner.limits = dataclasses.replace(OVERNIGHT_LIMITS, codes=runner.limits.codes)
    runner.enabled = OVERNIGHT_ENABLED and STRATEGY == "scalp"


async def _stop_overnight(runner: "overnight.OvernightRunner", task: "asyncio.Task[str]") -> None:
    """오버나잇 작업 정지 - 대기를 깨우고 진행 중인 라운드(주문·체결 확인)가 끝나기를 기다린다 (최대 INFLIGHT_WAIT_SEC).

    시간 초과(작업 취소)·작업 예외는 로그만 남긴다 - 세션 정리를 막지 않게. 이 대기 중 세션이 취소되면 CancelledError 가
    그대로 올라간다 (run_session 이 받아 정리를 끝까지 한다).

    Args:
        runner: 오버나잇 실행기.
        task: `overnight.run_overnight` 작업.
    """
    runner.stop()
    try:
        result = await asyncio.wait_for(task, INFLIGHT_WAIT_SEC)
    except asyncio.TimeoutError:
        logger.warning("오버나잇 작업이 %d초 안에 끝나지 않았습니다 - 오버나잇 종목 주문·보유를 계좌에서 확인하세요",
                       INFLIGHT_WAIT_SEC)
    except Exception:
        logger.exception("오버나잇 작업 예외 - 세션 정리는 계속합니다")
    else:
        logger.info("오버나잇 작업 종료: %s", result)


async def _run_session_alloc(stop_event: asyncio.Event) -> str:
    """자산배분 하루 세션 (STRATEGY=alloc): 장 시작 대기 → `alloc_runner.run_alloc_session` → 장 마감 정리.

    -3% 자동 킬 스위치는 쓰지 않는다(낙폭 한도가 대신 - 스펙 §3-1). 킬 스위치 객체는 수동 '전량매도'용으로만
    세션에 걸어 둔다(발동하면 KILL_SWITCH_EVENT 로 세션이 끝난다). 장 마감·킬 스위치·낙폭 정지로 끝나면
    체결 기록·보고서(`close_of_day`, 자산배분 절 포함)를 남긴다.

    Args:
        stop_event: 정지 요청 이벤트.

    Returns:
        "market_closed" | "stopped" | "kill_switch" | "drawdown_halt"
    """
    global _active_kill_switch, _session_day
    KILL_SWITCH_EVENT.clear()
    executor = OrderExecutor(env_dv=ENV_DV)
    kill_switch = KillSwitch(executor)
    params, limits = ALLOC_PARAMS, ALLOC_LIMITS
    BOT_STATE.set_session(ENV_DV, "off", {c: c for c in params.assets}, STRATEGY)
    writer = DailyJsonlWriter(resolve_log_dir(), "alloc", data_retention_days())
    state = await asyncio.to_thread(AllocState().load)
    # 뉴스 스탠스는 재조정(15:10) 때 그때 파일을 읽는다 (설정 켜짐 여부도 부를 때의 값). 정지 요청은 워커 스레드의
    # 재조정이 매수 조각·재주문 라운드마다 본다 (`stop_event.is_set` 은 플래그만 읽는다)
    runner = alloc_runner.AllocRunner(_alloc_broker_factory(executor), params, limits, state, writer=writer,
                                      now=_alloc_clock, stance=lambda: news_stance.NEWS.view(NEWS_ENABLED),
                                      news_enabled=NEWS_ENABLED, stop=stop_event.is_set)
    runner.news_limits = NEWS_LIMITS
    logger.info("전략: alloc | 파라미터 %s | 한도 %s", dataclasses.asdict(params), dataclasses.asdict(limits))
    BOT_STATE.set_status("waiting_market")
    if not await wait_until_market_open(stop_event):
        writer.close()
        return "stopped"
    day = _alloc_clock().date()  # 세션 날짜 - 밤새 대기 뒤 다음 날 끝나도 마감 정리·다음 세션 대기는 이 날짜 기준
    _session_day = day
    mode = "실전" if data_fetcher.is_real_env(ENV_DV) else "모의"
    _active_kill_switch = kill_switch
    BOT_STATE.set_status("running")
    BOT_STATE.add_event("system", f"세션 시작 ({mode}, 자산배분{' dry run' if limits.dry_run else ''})")
    logger.info("자동매매 봇 시작 (%s, 자산배분)", mode)
    watch: Dict[str, Any] = {"down": False, "battery": None}

    def on_tick() -> None:
        """연결 끊김·복구 칩, 배터리 전환 (초단타 세션 루프와 같은 점검), 뉴스 스탠스 갱신 이벤트 (60초에 한 번).

        PC 대기 감지는 이 루프(계좌 조회를 기다림)가 아니라 따로 도는 멈춤 감시(session_watch.start_pause_watch)가 한다.
        """
        watch["down"] = session_watch.watch_network(watch["down"], ka.net_status())
        watch["battery"] = session_watch.watch_power(watch["battery"], power_status())
        _poll_news()

    def refresh(r: "alloc_runner.AllocRunner") -> None:
        """대시보드 설정 변경을 다음 판단부터 반영 (뉴스 켜짐은 실행기가 다음 계좌 조회 때 낙폭 고점을 조정하며 바꾼다)."""
        r.params, r.limits = ALLOC_PARAMS, ALLOC_LIMITS
        r.news_limits = NEWS_LIMITS
        r.request_news_enabled(NEWS_ENABLED)

    reason = "error"
    pause_watch = session_watch.start_pause_watch()  # PC 대기 등 정지 감지 (1초, 세션 루프와 따로)
    try:
        keep_awake(True)
        await asyncio.to_thread(_overnight_leftover_warning)  # 자산배분은 오버나잇을 쓰지 않는다 - 남은 보유는 대상 밖
        reason = await alloc_runner.run_alloc_session(runner, stop_event, KILL_SWITCH_EVENT,
                                                      market_open=is_market_open, now=_alloc_clock,
                                                      refresh=refresh, on_tick=on_tick, tick_sec=ALLOC_TICK_SEC)
        logger.info("세션 종료: %s", reason)
    finally:
        _active_kill_switch = None
        keep_awake(False)
        session_watch.stop_pause_watch(pause_watch)
        BOT_STATE.clear_alert("network")
        BOT_STATE.clear_alert("power")
        BOT_STATE.set_status("stopping")
        writer.close()
        if reason in ("market_closed", "kill_switch", "drawdown_halt"):
            try:
                await asyncio.to_thread(close_of_day, day)
            except Exception:
                logger.exception("장 마감 정리(체결 내역·보고서) 실패")
        BOT_STATE.add_event("system", f"세션 종료 ({reason})")
    return reason


def _open_position_store(kill_switch: KillSwitch) -> PositionStore:
    """봇 포지션 저장 파일을 열고 그날 값(킬 스위치 기준·초단타 실현손익)을 이어 받는다 (파일 I/O - to_thread).

    같은 날 재시작이면 킬 스위치는 그날 처음 정한 기준 자산으로, 하루 손실 한도는 앞 세션 손익부터 센다.
    날짜가 바뀌었으면 그날 값만 비운다(포지션·결과 불명 주문은 유지 - 다음 날에도 이어서 관리).

    Args:
        kill_switch: 이 세션의 킬 스위치 (기준을 넣고, 새로 정한 기준을 저장하게 연결한다).

    Returns:
        연 저장소 (모듈 전역 `_position_store` 에도 둔다).
    """
    global _position_store, _pnl_carry
    store = PositionStore().load()
    today = date.today().isoformat()
    store.start_day(today)
    _position_store = store
    _pnl_carry = (today, store.pnl_today)
    if store.kill_baseline:
        kill_switch.baseline_total_eval = store.kill_baseline
        BOT_STATE.update_kill_switch(baseline=store.kill_baseline, threshold=kill_switch.loss_rate, triggered=False)
        logger.info("킬 스위치 기준 자산: 오늘 앞 세션 값 %s원을 이어 씁니다", f"{store.kill_baseline:,.0f}")
    kill_switch.on_baseline = store.set_kill_baseline
    if store.pnl_today:
        logger.info("오늘 앞 세션 초단타 실현손익 %s원을 하루 손실 한도에 이어 셉니다", f"{store.pnl_today:+,.0f}")
    return store


def _sync_holdings_at_start(clients: List["SignalClient"]) -> Optional[Dict[str, int]]:
    """세션 시작 계좌 보유 대조 (구독 전, to_thread). 3번까지 다시 묻고, 그래도 실패면 종목별로 틱에서 다시 대조한다.

    대조 전에는 그 종목의 신규 매수를 보류한다(`SignalClient._needs_sync`) - 저장된 봇 포지션을 모른 채 겹쳐 사지 않게.
    저장 파일에만 있고 관심종목에 없는 종목은 관리하지 않으므로 알린다.

    Args:
        clients: 이 세션의 클라이언트들.

    Returns:
        한 번의 조회로 모두 대조했으면 그 계좌 보유 {코드: 주} (오버나잇 남은 보유 대조에도 씀), 조회 실패면 None.
    """
    store = _position_store
    assert store is not None  # run_session 이 먼저 연다
    holdings = None
    for attempt in range(3):
        holdings = data_fetcher.get_holdings_checked(ENV_DV, fresh=True)
        if holdings is not None:
            break
        if attempt < 2:
            time.sleep(HOLDINGS_SYNC_RETRY_SEC)
    codes = {c.stock_code for c in clients}
    for code in sorted((set(store.positions) | set(store.unresolved)) - codes):
        BOT_STATE.add_event("error", f"저장된 봇 포지션·주문이 있는 {code} 이(가) 관심종목에 없어 관리하지 않습니다 - "
                            "계좌를 확인해 직접 정리하세요", code=code)
    if holdings is None:
        logger.warning("세션 시작 잔고 대조 실패 - 종목별로 다시 확인할 때까지 신규 매수를 보류합니다")
        BOT_STATE.add_event("system", "세션 시작 잔고 확인 실패 - 종목별로 확인될 때까지 신규 매수 보류")
        for c in clients:
            c._needs_sync = True
        return None
    held = {} if holdings.empty else {str(r.stock_code): int(r.quantity) for r in holdings.itertuples()}
    for c in clients:
        c._apply_account_holdings(held.get(c.stock_code, 0))
    BOT_STATE.clear_alert("leftover")  # 지난 세션이 남긴 포지션은 위에서 이어 받았거나 지웠다
    return held


def _report_leftovers(clients: List["SignalClient"]) -> None:
    """세션 종료 때 남은 봇 포지션·결과 불명 주문을 오류 이벤트·경고 칩으로 알린다 (to_thread, 저장은 이미 되어 있음).

    계좌를 한 번 다시 보고, 엔진에는 있는데 계좌에 없는 포지션(킬 스위치·직접 매도로 이미 팔림)은 지운다.
    조회가 실패하면 엔진 기준으로 알린다.

    Args:
        clients: 이 세션의 클라이언트들.
    """
    left = [c for c in clients if c.scalper is not None and (c.scalper.position or c._unresolved)]
    if not left:
        BOT_STATE.clear_alert("leftover")
        return
    holdings = data_fetcher.get_holdings_checked(ENV_DV, fresh=True)
    held = None if holdings is None else (
        {} if holdings.empty else {str(r.stock_code): int(r.quantity) for r in holdings.itertuples()})
    positions, orders = [], []
    for c in left:
        eng = c.scalper
        assert eng is not None
        if c._unresolved is not None:
            u = c._unresolved
            orders.append(f"{c.stock_name} {'매수' if u.decision.action == 'BUY' else '매도'} {u.decision.qty}주")
        if eng.position is not None:
            if held is not None and held.get(c.stock_code, 0) <= 0 and c._unresolved is None:
                eng.position = None  # 이미 계좌에 없음 (킬 스위치·직접 매도)
                c._persist()
            else:
                positions.append(f"{c.stock_name} {eng.position.qty}주")
    msgs = []
    if positions:
        msgs.append("초단타 포지션이 남은 채 세션 종료: " + ", ".join(positions) + " - 다음 세션 시작 때 이어서 관리합니다"
                    + ("" if held is not None else " (계좌 확인 실패 - 직접 확인하세요)"))
    if orders:
        msgs.append("결과 확인 안 된 주문을 남긴 채 세션 종료: " + ", ".join(orders) + " - 다음 세션 시작 때 잔고로 확정합니다")
    for m in msgs:
        logger.error(m)
        BOT_STATE.add_event("error", m)
    if msgs:
        BOT_STATE.set_alert("leftover", "critical", " / ".join(msgs))
    else:
        BOT_STATE.clear_alert("leftover")


def close_of_day(day: Optional[date] = None) -> None:
    """세션 종료(장 마감·킬 스위치) 정리: 실제 체결 내역 기록 → 보고서 → 마감 요약 이벤트 (블로킹 - to_thread).

    체결 내역을 못 받아도 보고서는 쓴다(실제 체결 대조 절만 빠짐). 요약은 체결 내역을 받은 날만.

    Args:
        day: 세션 날짜 (None 이면 오늘 - 자산배분은 밤새 대기 뒤 다음 날 끝난 세션도 그 날짜로 정리한다).
    """
    recorded = record_fills(ENV_DV, data_fetcher.get_daily_fills, day)
    r = write_daily_report(day)
    if recorded and r is not None and r.get("fills"):
        BOT_STATE.add_event("system", close_summary_text(r["fills"]), notify=True)


def write_daily_report(day: Optional[date] = None) -> Optional[Dict[str, Any]]:
    """세션 종료 시 그날 로그 분석 보고서를 저장한다 (logs/<env>/reports/, 실패해도 예외를 올리지 않음)

    Args:
        day: 보고서 날짜 (None 이면 오늘).

    Returns:
        분석 결과 (실제 체결 대조 `fills` 포함), 실패면 None.
    """
    try:
        r = analyze(days=1, shadow=True, end=day)
        path = write_report(days=1, end=day, result=r, session_end=True)  # 자산배분·오버나잇 절도 붙인다 (체결 조회를 한 뒤)
        lv = r["levels"]
        n_err = lv.get("ERROR", 0) + lv.get("CRITICAL", 0)
        logger.info("일일 로그 보고서 저장: %s (오류 %d, 경고 %d)", path, n_err, lv.get("WARNING", 0))
        return r
    except Exception:
        logger.exception("일일 로그 보고서 생성 실패")
        return None


WARM_UP_MAX_PAGES = 4  # 분봉 1쪽 = 30분. 2시간이면 가장 긴 EMA(느린 EMA·추세 EMA 최대 3600초)도 충분
STANCE_ANCHOR_RETRY_SEC = 60.0  # 기준 종목 전일 종가를 못 받았을 때(아침 Wi-Fi 끊김 등) 다시 묻는 간격


def _stance_needed(client: "SignalClient") -> bool:
    """이 클라이언트 엔진에 전일 종가가 필요한지: 시장 스탠스 기준 종목(REGIME_REF)이고, 실제 엔진이 스탠스를 켰거나 가상(섀도)
    매매가 돌 때 - 섀도는 늘 스탠스 켬/끔 변형 하나를 돌린다(`presets.shadow_variants`).

    가상 엔진 dict 는 돌지 않는다: 세션 루프(이벤트 루프 스레드)도 부르는데, 그 dict 는 기준 종목 틱 스레드가 설정 변경 때
    고친다(`ShadowBook.set_params`) - 도는 중에 바뀌면 RuntimeError 로 세션이 끝났다.

    Args:
        client: 대상 클라이언트.

    Returns:
        필요하면 True.
    """
    if client.stock_code != REGIME_REF or client.scalper is None:
        return False
    return SCALP_PARAMS.stance or (SHADOW_ENABLED and client.shadow is not None)


async def _retry_stance_anchor(now: float) -> None:
    """기준 종목 엔진에 전일 종가가 없으면 STANCE_ANCHOR_RETRY_SEC 마다 다시 받아 둔다 (세션 루프가 부른다).

    받은 값은 기준 종목 틱 스레드가 엔진·가상 엔진에 넣는다(`offer_anchor`) - 엔진 상태는 그 종목 스레드에서만 바꾼다.
    이미 있거나, 받아 둔 값이 아직 반영되지 않았거나, 필요 없으면(`_stance_needed`) 묻지 않는다. 묻는 코드는 찾은 클라이언트의
    것이다(그사이 설정이 기준 종목을 바꿔도 다른 종목 값을 넣지 않게). 조회 실패·예외는 중립 그대로 - 시장 스탠스 때문에
    세션이 끝나지 않게 예외도 여기서 삼킨다(세션마다 한 번만 스택).

    Args:
        now: 지금 (time.monotonic).
    """
    ref = _active_clients.get(REGIME_REF)
    if ref is None:
        return
    try:
        if (ref.scalper is None or ref.scalper.prev_close or ref.anchor_pending or now < ref._anchor_next
                or not _stance_needed(ref)):
            return
        ref._anchor_next = now + STANCE_ANCHOR_RETRY_SEC
        _, prev_close = await asyncio.to_thread(data_fetcher.get_day_anchor, ref.stock_code, ENV_DV)
        if prev_close:
            ref.offer_anchor(prev_close)
    except Exception:
        if not ref._anchor_error_logged:
            ref._anchor_error_logged = True
            logger.exception("시장 스탠스 전일 종가 재조회 실패 (%s) - 중립으로 계속", ref.stock_code)


def _warm_up_pages(params: List[ScalpParams]) -> int:
    """워밍업에 받을 분봉 쪽 수 (1쪽 = 30분). 엔진들의 가장 긴 EMA·추세 기간·60분 국면 비교를 덮는다.

    Args:
        params: 채울 엔진들의 파라미터 (운영 + 섀도).

    Returns:
        1 ~ WARM_UP_MAX_PAGES.
    """
    need = 0.0
    for p in params:
        trend = p.trend_sec if p.trend_sec > 0 else 900.0  # 추세 EMA 는 꺼져 있어도 900초로 갱신된다
        need = max(need, p.slow_sec, trend, 3600.0 if p.regime_hour_pct > 0 else 0.0)
    return max(1, min(WARM_UP_MAX_PAGES, math.ceil(need / 1800)))


def warm_up_scalper(client: "SignalClient") -> None:
    """오늘 1분봉으로 초단타 지표를 미리 채운다. 실패해도 평소처럼 실시간 틱으로 준비한다.

    블로킹 KIS 호출(분봉)이라 세션이 to_thread 로 부른다.

    Args:
        client: 대상 클라이언트 (엔진이 없으면 아무것도 안 함).
    """
    eng = client.scalper
    shadow = client.shadow if SHADOW_ENABLED else None
    regime = SCALP_PARAMS.regime_day_pct > 0 or SCALP_PARAMS.regime_hour_pct > 0
    stance = _stance_needed(client)  # 시장 스탠스 기준 종목 - 전일 종가가 있어야 등급을 계산한다
    # 추격 한도는 추세 필터를 꺼도 추세 EMA(900초)를 기준으로 쓰므로 데워 둬야 한다
    if eng is None or (SCALP_PARAMS.trend_sec <= 0 and SCALP_PARAMS.slow_sec <= 60 and SCALP_PARAMS.max_chase_pct <= 0
                       and shadow is None and not regime and not stance):
        return
    shadow_day = shadow is not None and any(e.params.regime_day_pct > 0 for e in shadow.engines.values())
    # 장중에 켜도 일간 하락을 시가 기준으로(없으면 첫 틱을 시가로), 시장 스탠스는 전일 종가 기준으로 - 일봉 한 번
    if SCALP_PARAMS.regime_day_pct > 0 or shadow_day or stance:
        day_open, prev_close = data_fetcher.get_day_anchor(client.stock_code, ENV_DV)
        if day_open:
            eng.set_day_open(day_open)
            if shadow is not None:
                shadow.set_day_open(day_open)
        if prev_close:
            eng.set_prev_close(prev_close)
            if shadow is not None:
                shadow.set_prev_close(prev_close)
    params = [SCALP_PARAMS] + ([e.params for e in shadow.engines.values()] if shadow is not None else [])
    pages = _warm_up_pages(params)
    bars = data_fetcher.get_intraday_minutes(client.stock_code, ENV_DV, pages=pages)
    points = [(t.timestamp(), px) for t, px in bars]
    n = eng.seed(points)
    if shadow is not None:
        shadow.seed(points)  # 가상 엔진도 같은 조건에서 시작 (추세 필터 준비 시간 차이로 비교가 틀어지지 않게)
    if n:
        span = (bars[-1][0] - bars[0][0]).total_seconds() / 60 if len(bars) > 1 else 0
        logger.info("초단타 지표 워밍업: %s 분봉 %d개(%.0f분)로 채움", client.stock_name, n, span)
    else:
        logger.info("초단타 지표 워밍업 생략 (%s 분봉 없음) - 실시간 틱으로 준비", client.stock_name)


async def run_bot(stop_event: asyncio.Event, *, daily: bool = False) -> str:
    """
    인증 후 세션 실행. daily=True 면 장 마감 뒤 다음 거래일까지 대기하며 반복한다 (서비스 모드).
    킬 스위치 발동 시에는 반복하지 않고 멈춘다 (사람이 확인 후 재시작).

    서비스 모드는 세션 예외 시 SESSION_RETRY_SEC 간격으로 재시도한다.
    CLI(daily=False)는 예외를 그대로 올린다. 로그 파일 설치는 하지 않는다(호출부 담당).

    Args:
        stop_event: 정지 요청 이벤트.
        daily: True 면 서비스 모드(대시보드), False 면 하루 1세션(CLI).

    Returns:
        마지막 세션 종료 사유 "market_closed" | "kill_switch" | "stopped".

    Raises:
        SystemExit: KIS_ENV 값 오류 또는 KIS 인증 실패 (일시 장애는 _auth_with_retry 가 다시 시도한 뒤).
    """
    global _main_loop
    _main_loop = asyncio.get_running_loop()
    _main_loop.set_exception_handler(asyncio_exception_handler)

    if ENV_DV not in ("real", "demo", "prod", "vps"):
        BOT_STATE.set_status("error", f"KIS_ENV 값 오류: {ENV_DV}")
        raise SystemExit(f"KIS_ENV 값이 올바르지 않습니다: {ENV_DV!r} (real/demo)")

    BOT_STATE.set_status("starting")
    svr = _svr_for_env(ENV_DV)
    if not await _auth_with_retry(svr, stop_event):
        BOT_STATE.set_status("stopped")
        return "stopped"
    logger.info("KIS 인증 완료 (svr=%s, env=%s)", svr, ENV_DV)

    global _session_day
    failures = 0
    while True:
        try:
            _session_day = None
            reason = await run_session(stop_event)
            failures = 0
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if not daily:
                raise
            # 서비스 모드는 무인 운영이므로 한 번의 오류(로그 파일·설정·워밍업 등)로 영영 멈추지 않게 한다
            wait = SESSION_RETRY_SEC[min(failures, len(SESSION_RETRY_SEC) - 1)]
            failures += 1
            logger.exception("세션 오류 - %d분 뒤 다시 시도 (연속 %d회)", wait // 60, failures)
            BOT_STATE.add_event("error", f"세션 오류 {type(e).__name__}: {e} - {wait // 60}분 뒤 재시도")
            BOT_STATE.set_status("waiting_market", f"세션 오류 - {wait // 60}분 뒤 재시도")
            if await _sleep_or_stop(stop_event, wait):
                BOT_STATE.set_status("stopped")
                return "stopped"
            continue
        if reason == "kill_switch":
            BOT_STATE.set_status("kill_switch", "킬 스위치 발동 - 계좌 확인 후 수동 재시작")
            return reason
        if reason == "drawdown_halt":  # 자산배분 낙폭 한도 - 사람이 계좌 확인 뒤 대시보드 '재개'
            BOT_STATE.set_status("drawdown_halt", "낙폭 한도 - 계좌 확인 후 대시보드에서 '재개'")
            return reason
        if reason == "stopped" or not daily or stop_event.is_set():
            BOT_STATE.set_status("stopped")
            return reason
        # 장 마감 → 세션 날짜의 자정이 지날 때까지 기다린 뒤 다음 거래일 장 시작 대기
        logger.info("장 마감 - 다음 거래일까지 대기")
        BOT_STATE.set_status("waiting_market", "장 마감 - 다음 거래일 대기")
        today = _session_day or date.today()
        while date.today() == today:
            if await _sleep_or_stop(stop_event, 60):
                BOT_STATE.set_status("stopped")
                return "stopped"


def apply_saved_settings() -> None:
    """저장된 계좌 설정(config/bot_settings.<env>.json)을 이 모듈 전역에 적용한다 (CLI 용 - 대시보드와 같은 규칙).

    읽지 못하거나 규칙에 어긋나면 오류를 남기고 계좌 기본값(실전은 1회 주문 상한 10만원 등)을 쓴다.
    """
    from strategy_builder.runtime import BotSettings, SettingsError

    try:
        settings = BotSettings.load()
    except (SettingsError, ValueError, OSError) as e:
        logger.error("설정 파일을 읽지 못해 계좌 기본값을 씁니다: %s", e)
        settings = BotSettings.defaults_for(profile.current())
    settings.apply(sys.modules[__name__])
    logger.info("설정 적용: 전략 %s · 관심종목 %d개 · 1회 주문 상한 %s", STRATEGY, len(WATCHLIST),
                f"{MAX_ORDER_AMOUNT:,}원" if MAX_ORDER_AMOUNT else "없음")


async def main() -> None:
    """CLI: 저장된 계좌 설정을 적용하고 하루 세션 1회 실행 (Ctrl+C 로 정지). DISCORD_WEBHOOK_URL 이 있으면 알림도."""
    setup_file_logging()
    notify.install()
    try:
        apply_saved_settings()
        await run_bot(asyncio.Event(), daily=False)
    finally:
        notify.uninstall()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("사용자에 의해 중단됨")
