"""
검토기 입력(TradeContext) 생성

`build_trade_context` 는 네트워크를 쓰지 않는 순수 함수다. 실시간 봇은 KIS 에서 받은
일봉·호가·뉴스·수급을 넣고, 과거 리플레이(scripts/review_backtest.py)는 CSV 일봉만 넣는다.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

import pandas as pd

from strategy_builder.core import indicators


@dataclass
class TradeContext:
    """시그널 1건에 대한 시장 스냅샷 (값이 없으면 None)"""

    stock_code: str
    stock_name: str
    action: str  # "BUY" / "SELL"
    signal_reason: str
    price: float
    as_of: str  # YYYYMMDD

    rsi14: Optional[float] = None
    ret_1d_pct: Optional[float] = None
    ret_5d_pct: Optional[float] = None
    ret_20d_pct: Optional[float] = None
    disparity_ma20: Optional[float] = None  # 현재가 / MA20 × 100
    disparity_ma60: Optional[float] = None
    atr_pct: Optional[float] = None  # ATR14 / 현재가 × 100
    volume_ratio: Optional[float] = None  # 직전 완성봉 거래량 / 20일 평균
    drawdown_60d_pct: Optional[float] = None  # 60일 고점 대비 하락률

    orderbook_imbalance: Optional[float] = None  # 총 매수잔량 / 총 매도잔량
    position_pct: Optional[float] = None  # 기존 보유 평가액 / 총평가금액 × 100

    foreign_net_5d: Optional[int] = None  # 외국인 순매수 수량 합
    institution_net_5d: Optional[int] = None
    news_titles: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """모든 필드 dict (검토 로그 기록용)."""
        return asdict(self)


def _pct(a: Optional[float], b: Optional[float]) -> Optional[float]:
    """a 가 b 대비 몇 % 변했는지 (소수 둘째 자리). 값이 없거나 NaN 이거나 b 가 0 이면 None."""
    if a is None or b is None:
        return None
    a, b = float(a), float(b)
    if b == 0 or math.isnan(a) or math.isnan(b):
        return None
    return round((a / b - 1.0) * 100, 2)


def _last(series: Optional[pd.Series]) -> Optional[float]:
    """시리즈 마지막 값 (없거나 비었거나 NaN 이면 None)."""
    if series is None or series.empty:
        return None
    v = series.iloc[-1]
    return None if pd.isna(v) else float(v)


def build_trade_context(
    stock_code: str,
    stock_name: str,
    daily: pd.DataFrame,
    price: float,
    *,
    action: str = "BUY",
    signal_reason: str = "",
    orderbook: Optional[Dict[str, Any]] = None,
    position_pct: Optional[float] = None,
    investor_flows: Optional[pd.DataFrame] = None,
    news: Optional[List[Dict[str, Any]]] = None,
) -> TradeContext:
    """시그널 1건의 시장 스냅샷을 만든다 (네트워크 없음, 실시간·리플레이 공용 피처 코드).

    Args:
        stock_code: 종목코드.
        stock_name: 종목명.
        daily: 일봉 DataFrame[date, open, high, low, close, volume] (과거→최근). 마지막 행이
            당일(실시간 반영) 봉이어도 되고 확정 봉이어도 된다.
        price: 판단 시점 가격 (마지막 봉 종가와 같아도 됨)
        orderbook: data_fetcher.get_orderbook 결과 또는 폴링 payload["data"]
        investor_flows: data_fetcher.get_investor_flows 결과
        news: data_fetcher.get_news_titles 결과
        action: "BUY" / "SELL".
        signal_reason: 시그널 근거 문장.
        position_pct: 기존 보유 평가액 / 총평가금액 × 100.

    Returns:
        TradeContext. 일봉이 2개 미만이면 지표 필드는 None, 기간이 모자란 지표도 None.
    """
    as_of = str(daily["date"].iloc[-1]) if not daily.empty and "date" in daily else ""
    ctx = TradeContext(
        stock_code=stock_code,
        stock_name=stock_name,
        action=action,
        signal_reason=signal_reason,
        price=float(price),
        as_of=as_of,
        position_pct=None if position_pct is None else round(float(position_pct), 2),
    )

    if daily is not None and len(daily) >= 2:
        close = daily["close"].astype(float)
        ctx.rsi14 = _round(_last(indicators.calc_rsi(daily, 14)))
        ctx.ret_1d_pct = _pct(price, close.iloc[-2])
        if len(close) > 5:
            ctx.ret_5d_pct = _pct(price, close.iloc[-6])
        if len(close) > 20:
            ctx.ret_20d_pct = _pct(price, close.iloc[-21])
        ma20 = _last(indicators.calc_ma(daily, 20))
        ma60 = _last(indicators.calc_ma(daily, 60))
        ctx.disparity_ma20 = _round(price / ma20 * 100) if ma20 else None
        ctx.disparity_ma60 = _round(price / ma60 * 100) if ma60 else None
        atr = _last(indicators.calc_atr(daily, 14))
        ctx.atr_pct = _round(atr / price * 100) if atr and price else None
        if "volume" in daily and len(daily) > 21:
            vol = daily["volume"].astype(float)
            avg20 = vol.iloc[-22:-2].mean()  # 마지막(진행 중일 수 있는) 봉 제외
            ctx.volume_ratio = _round(vol.iloc[-2] / avg20) if avg20 else None
        high60 = daily["high"].astype(float).tail(60).max()
        ctx.drawdown_60d_pct = _pct(price, high60)

    if orderbook:
        bid = float(orderbook.get("total_bid_volume") or 0)
        ask = float(orderbook.get("total_ask_volume") or 0)
        if bid > 0 and ask > 0:
            ctx.orderbook_imbalance = _round(bid / ask)

    if investor_flows is not None and not investor_flows.empty:
        ctx.foreign_net_5d = int(investor_flows["foreign"].sum())
        ctx.institution_net_5d = int(investor_flows["institution"].sum())

    if news:
        ctx.news_titles = [n["title"] for n in news if n.get("title")][:10]

    return ctx


def _round(v: Optional[float], nd: int = 2) -> Optional[float]:
    """nd 자리 반올림 (None·NaN·무한대는 None)."""
    if v is None:
        return None
    v = float(v)
    return None if math.isnan(v) or math.isinf(v) else round(v, nd)


class MarketExtrasCache:
    """
    뉴스·수급처럼 자주 바뀌지 않는 부가 데이터를 TTL 캐시로 가져온다
    (검토 1건마다 KIS 호출을 2번 더 하지 않도록). 스레드 안전.
    """

    def __init__(
        self,
        fetch_news: Callable[[str, str], List[Dict[str, Any]]],
        fetch_flows: Callable[[str, str], Optional[pd.DataFrame]],
        ttl_sec: float = 600,
    ) -> None:
        """
        Args:
            fetch_news: (종목코드, env_dv) → 뉴스 제목 dict 목록 (data_fetcher.get_news_titles).
            fetch_flows: (종목코드, env_dv) → 투자자 동향 DataFrame (data_fetcher.get_investor_flows).
            ttl_sec: 캐시 유효 시간(초).
        """
        self._fetch_news = fetch_news
        self._fetch_flows = fetch_flows
        self._ttl = ttl_sec
        self._cache: Dict[str, Tuple[Any, ...]] = {}
        self._lock = threading.Lock()
        self._fetch_locks: Dict[str, threading.Lock] = {}  # 종목별 조회는 한 번에 하나 (동시 미스 시 중복 호출 방지)

    def _cached(self, stock_code: str) -> Optional[Tuple[List[Dict[str, Any]], Optional[pd.DataFrame]]]:
        """TTL 안의 (뉴스, 수급) 캐시 (없거나 만료면 None)."""
        with self._lock:
            hit = self._cache.get(stock_code)
            if hit and time.monotonic() - hit[0] < self._ttl:
                return hit[1], hit[2]
            return None

    def get(self, stock_code: str, env_dv: str) -> Tuple[List[Dict[str, Any]], Optional[pd.DataFrame]]:
        """(뉴스, 수급) 을 캐시에서, 없으면 조회해서 돌려준다.

        같은 종목의 동시 미스는 종목별 잠금으로 한 번만 조회한다. 둘 다 비었으면 조회 실패일 수 있어 캐시하지 않는다.

        Args:
            stock_code: 종목코드.
            env_dv: KIS 환경 ("real"/"demo").

        Returns:
            (뉴스 제목 dict 목록, 투자자 동향 DataFrame).
        """
        hit = self._cached(stock_code)
        if hit is not None:
            return hit
        with self._lock:
            fetch_lock = self._fetch_locks.setdefault(stock_code, threading.Lock())
        with fetch_lock:
            hit = self._cached(stock_code)  # 기다리는 동안 다른 스레드가 받아왔으면 그것을 쓴다
            if hit is not None:
                return hit
            news = self._fetch_news(stock_code, env_dv)
            flows = self._fetch_flows(stock_code, env_dv)
            empty = not news and (flows is None or getattr(flows, "empty", False))
            if not empty:  # 둘 다 비었으면(조회 실패일 가능성) 캐시하지 않고 다음에 다시 조회
                with self._lock:
                    self._cache[stock_code] = (time.monotonic(), news, flows)
            return news, flows
