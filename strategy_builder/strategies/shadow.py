"""
가상(섀도) 매매 - 같은 실시간 틱에 파라미터가 다른 초단타 엔진 여러 개를 붙여, 주문 없이 손익만 기록한다.

실제 주문은 운영 설정 엔진 하나(`SignalClient.scalper`)만 낸다. 섀도 엔진은 매일 "오늘 어느 프리셋이
나았나"를 쌓아, 며칠치 틱을 모아 재생해야만 비교할 수 있던 것을 운영 중에 자동으로 모은다.

체결은 재생 백테스트와 같은 규칙(`simulate_fill`: 매수 매도1·매도 매수1, 실패 없음)이라 실제 체결보다
낙관적이다. 짝 종목 금지·주문 상한·매수 가능·국면 검토·킬 스위치 같은 계좌 단위 안전장치는 보지 않는다
(종목별 순수 엔진 비교). 그래서 실제 결과와의 차이는 '현재 설정(가상)' 행과 실제 체결을 비교해 본다.
네트워크·파일 접근이 없는 순수 로직이다(기록은 호출부 몫).
"""

from __future__ import annotations

from typing import Dict, List, Mapping, Optional, Tuple, Union

from .market_stance import MarketStance
from .scalper import ScalpEngine, ScalpParams, Trade, simulate_fill


class ShadowBook:
    """종목 1개의 가상 매매 묶음: 변형 이름(프리셋 key 등) → 엔진.

    실시간에서는 그 종목의 워커 스레드 하나만 부른다(종목별 틱은 순서대로 처리됨).

    Attributes:
        engines: 변형 이름 → 가상 엔진 (결정은 곧바로 가상 체결로 알린다).
    """

    def __init__(self, variants: Mapping[str, ScalpParams]) -> None:
        """변형마다 엔진을 만든다.

        Args:
            variants: 변형 이름 → 파라미터 (보통 `presets.shadow_variants(SCALP_PARAMS)`).
        """
        self.engines: Dict[str, ScalpEngine] = {}
        self._last: Optional[Tuple[float, float, Optional[float]]] = None  # (ts, 현재가, 매수1)
        self._open: Optional[Tuple[float, Optional[str]]] = None  # set_day_open 으로 받은 (시가, 날짜) - 새 변형에도 넣는다
        self._prev: Optional[Tuple[float, Optional[str]]] = None  # set_prev_close 로 받은 (전일 종가, 날짜) - 새 변형에도
        self.set_params(variants)

    def set_params(self, variants: Mapping[str, ScalpParams]) -> None:
        """파라미터 교체 (운영 설정 변경 반영). 있는 엔진은 상태를 유지한 채 params 만 바꾼다.

        목록에서 빠진 변형은 버린다(가상 포지션도 기록 없이 사라짐). 새 변형은 새 엔진으로 시작하되,
        받아 둔 시가와 다른 엔진의 오늘 분별 가격으로 지표를 채워 장중에 생겨도 준비 상태로 멈추지 않게 한다.

        Args:
            variants: 변형 이름 → 파라미터.
        """
        for key in list(self.engines):
            if key not in variants:
                del self.engines[key]
        donor = next(iter(self.engines.values()), None)  # 기존 엔진 - 새 변형의 지표를 채울 가격 기록
        for key, params in variants.items():
            eng = self.engines.get(key)
            if eng is not None:
                eng.params = params
                continue
            eng = ScalpEngine(params)
            if self._open is not None:
                eng.set_day_open(*self._open)
            if self._prev is not None:
                eng.set_prev_close(*self._prev)
            if donor is not None:
                points, day = donor.minute_prices()
                if day:
                    eng.seed(points, day)
            self.engines[key] = eng

    def seed(self, points: List[Tuple[float, float]]) -> None:
        """모든 가상 엔진의 지표를 과거 가격으로 미리 채운다 (`ScalpEngine.seed` 와 같은 규칙).

        Args:
            points: [(epoch 초, 가격), ...] (보통 오늘 1분봉 종가).
        """
        for eng in self.engines.values():
            eng.seed(points)

    def set_day_open(self, price: float, day: Optional[str] = None) -> None:
        """모든 가상 엔진에 그날 시가를 알린다 (`ScalpEngine.set_day_open` 과 같은 규칙, 나중에 생기는 변형에도).

        Args:
            price: 시가.
            day: 시가의 날짜 "YYYYMMDD" (없으면 엔진 규칙대로 오늘).
        """
        if price and price > 0:
            self._open = (price, day)
        for eng in self.engines.values():
            eng.set_day_open(price, day)

    def set_prev_close(self, price: float, day: Optional[str] = None) -> None:
        """모든 가상 엔진에 전일 종가를 알린다 (`ScalpEngine.set_prev_close` 와 같은 규칙, 나중에 생기는 변형에도).

        Args:
            price: 전일 종가.
            day: 이 값을 쓸 날짜 "YYYYMMDD" (없으면 엔진 규칙대로 오늘).
        """
        if price and price > 0:
            self._prev = (price, day)
        for eng in self.engines.values():
            eng.set_prev_close(price, day)

    def on_tick(self, ts: float, price: float, bid_volume: Optional[float] = None,
                ask_volume: Optional[float] = None, best_bid: Optional[float] = None,
                best_ask: Optional[float] = None,
                market_regime: Union[None, str, Mapping[str, Optional[str]]] = None,
                market_stance: Optional[MarketStance] = None) -> List[Tuple[str, Trade]]:
        """틱 1개를 모든 가상 엔진에 넣고 결정을 곧바로 가상 체결한다.

        Args:
            ts: 틱 시각(epoch 초).
            price: 현재가. None·0 이하면 무시한다.
            bid_volume: 총 매수잔량.
            ask_volume: 총 매도잔량.
            best_bid: 매수1 호가.
            best_ask: 매도1 호가.
            market_regime: 시장 기준 종목의 하락 국면 사유. 문자열이면 모든 변형에 같은 값, dict 면 변형별 값
                (시장 기준 종목의 같은 변형 엔진 국면 - 국면 끔/켬 변형이 실제로 그 설정일 때와 같게. 없는 변형은 None).
            market_stance: 기준 종목의 시장 스탠스 (모든 변형에 같은 값 - 가격만으로 정해져 변형마다 다르지 않다.
                켬/끔은 변형의 `stance` 파라미터가 가른다). None = 중립.

        Returns:
            이번 틱에 청산된 [(변형 이름, Trade)] (없으면 빈 목록).
        """
        if price is None or price <= 0:
            return []
        self._last = (ts, price, best_bid)
        closed: List[Tuple[str, Trade]] = []
        for key, eng in self.engines.items():
            eng.market_regime = market_regime.get(key) if isinstance(market_regime, Mapping) else market_regime
            eng.market_stance = market_stance
            decision = eng.on_tick(ts, price, bid_volume, ask_volume, best_bid, best_ask)
            if decision is None:
                continue
            trade = simulate_fill(eng, decision, ts, price, best_bid, best_ask)
            if trade is not None:
                closed.append((key, trade))
        return closed

    def close_all(self, reason: str = "세션 종료") -> List[Tuple[str, Trade]]:
        """남은 가상 포지션을 마지막 틱 가격(매수1, 없으면 현재가)으로 청산한다 (세션 정리용).

        장 마감 정리(flatten_at) 전에 봇을 멈춘 경우 기록이 비지 않게 한다. 틱을 받은 적이 없으면 아무것도 안 한다.

        Args:
            reason: 청산 사유.

        Returns:
            청산된 [(변형 이름, Trade)].
        """
        if self._last is None:
            return []
        ts, price, bid = self._last
        closed: List[Tuple[str, Trade]] = []
        for key, eng in self.engines.items():
            if eng.position is not None:
                closed.append((key, eng.confirm_sell(float(bid or price), ts, reason)))
        return closed

    def open_positions(self) -> Dict[str, int]:
        """가상 포지션을 들고 있는 변형 → 수량 (대시보드 표시·테스트용)."""
        return {k: e.position.qty for k, e in self.engines.items() if e.position is not None}
