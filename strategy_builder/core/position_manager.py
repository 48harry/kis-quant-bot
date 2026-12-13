"""
포지션 관리 모듈

Applied Skills: skills/investment-strategy-framework.md
- 현재 보유 포지션 조회
- 중복 주문 방지
"""

import logging
from typing import Any, Optional

import pandas as pd

from strategy_builder.core import data_fetcher

logger = logging.getLogger(__name__)


class PositionManager:
    """
    보유 포지션 관리 클래스
    """

    def __init__(self, env_dv: str = "real") -> None:
        """보유 종목 캐시를 비운 상태로 만든다 (KIS 호출 없음).

        Args:
            env_dv: 환경 구분 (real/demo)
        """
        self.env_dv = env_dv
        self._holdings_cache: Optional[pd.DataFrame] = None

    def get_positions(self, refresh: bool = False) -> pd.DataFrame:
        """
        현재 보유 종목 목록 조회

        Args:
            refresh: 캐시 무시하고 새로 조회

        Returns:
            DataFrame with columns:
            - stock_code: 종목코드
            - stock_name: 종목명
            - quantity: 보유수량
            - avg_price: 평균단가
            - current_price: 현재가
            - eval_amount: 평가금액
            - profit_loss: 평가손익
            - profit_rate: 수익률
            조회 실패도 빈 DataFrame 이라 무보유와 구분되지 않는다
            (구분이 필요하면 `fresh_holding_quantity`).
        """
        if refresh:
            data_fetcher.clear_balance_cache()  # 잔고 API 10초 캐시까지 비워야 진짜 새로 조회
        if self._holdings_cache is None or refresh:
            self._holdings_cache = data_fetcher.get_holdings(self.env_dv)

        return self._holdings_cache

    def fresh_holding_quantity(self, stock_code: str) -> Optional[int]:
        """캐시 없이 조회한 보유수량. 조회 실패 시 None (0 = 확실히 미보유)

        `get_holdings_checked(fresh=True)` 로 이 호출 이후에 시작된 잔고 조회 결과를 쓴다(워커 스레드에서
        호출). 캐시를 지우고 각자 조회하지 않으므로 여러 종목이 동시에 불러도 잔고 API 는 줄을 서서
        한 번씩만 나간다(EGW00215 원장 한도 예방). 초단타 대조·주문 결과 확인처럼 '조회 실패'와
        '0주'를 구분해야 하는 곳에서 쓴다 - 실패를 0 으로 읽으면 엔진 포지션이 지워진다.

        Args:
            stock_code: 종목코드(6자리).

        Returns:
            보유수량. 미보유면 0, 잔고 조회 실패면 None.
        """
        df = data_fetcher.get_holdings_checked(self.env_dv, fresh=True)
        if df is None:
            return None
        self._holdings_cache = df
        row = df[df["stock_code"] == stock_code] if not df.empty else df
        return int(row.iloc[0]["quantity"]) if not row.empty else 0

    def check_duplicate(self, stock_code: str) -> bool:
        """
        해당 종목 보유 여부 확인

        Args:
            stock_code: 종목코드

        Returns:
            True if already holding
        """
        holdings = self.get_positions()

        if holdings.empty:
            return False

        return stock_code in holdings["stock_code"].values

    def get_position(self, stock_code: str) -> Optional[dict[Any, Any]]:
        """
        특정 종목의 포지션 정보 조회

        Args:
            stock_code: 종목코드

        Returns:
            포지션 정보 dict 또는 None
        """
        holdings = self.get_positions()

        if holdings.empty:
            return None

        position = holdings[holdings["stock_code"] == stock_code]

        if position.empty:
            return None

        return position.iloc[0].to_dict()

    def get_holding_quantity(self, stock_code: str) -> int:
        """
        특정 종목의 보유수량 조회

        Args:
            stock_code: 종목코드

        Returns:
            보유수량 (미보유 시 0)
        """
        position = self.get_position(stock_code)

        if position is None:
            return 0

        return int(position.get("quantity", 0))

    def get_avg_price(self, stock_code: str) -> Optional[int]:
        """
        특정 종목의 평균단가 조회

        Args:
            stock_code: 종목코드

        Returns:
            평균단가 (미보유 시 None)
        """
        position = self.get_position(stock_code)

        if position is None:
            return None

        return int(position.get("avg_price", 0))

    def refresh(self) -> None:
        """캐시 무효화 (data_fetcher 잔고 캐시 포함). 다시 조회는 필요할 때 한다 -
        주문 직후 바로 조회하면 체결 전 잔고를 새 캐시로 담을 수 있고 호출 한도만 쓴다"""
        data_fetcher.clear_balance_cache()
        self._holdings_cache = None

