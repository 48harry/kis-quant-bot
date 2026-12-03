"""
주문 실행 모듈

Applied Skills: skills/investment-strategy-framework.md
- Signal → 실제 주문 변환
- 주문 전 검증 수행
- 주문 구분 매핑
"""

import logging
from typing import Tuple

import pandas as pd

import kis_auth as ka
from strategy_builder.core import data_fetcher, kis_tr, ticks
from strategy_builder.core.position_manager import PositionManager
from strategy_builder.core.signal import Action, Signal

logger = logging.getLogger(__name__)

ORDER_CASH_URL = "/uapi/domestic-stock/v1/trading/order-cash"

# 주문 구분 코드
ORD_DVSN_LIMIT = "00"  # 지정가
ORD_DVSN_MARKET = "01"  # 시장가


class OrderExecutor:
    """
    주문 실행 클래스
    """

    def __init__(self, env_dv: str = "demo", allow_duplicate_buy: bool = True) -> None:
        """실행기를 만든다 (KIS 호출 없음). `halt_buys` 는 False 로 시작한다.

        Args:
            env_dv: 환경 구분 (real/demo, prod/vps)
            allow_duplicate_buy: 중복 매수 허용 여부 (기본값: True)
                - True: 이미 보유 중인 종목도 추가 매수 가능
                - False: 이미 보유 중인 종목 매수 불가 (기존 동작)
        """
        self.env_dv = env_dv
        self.allow_duplicate_buy = allow_duplicate_buy
        self.position_manager = PositionManager(env_dv)
        # 킬 스위치가 켠다. 이후 매수 주문은 모두 거부 (매도는 허용 - 청산을 막지 않음)
        self.halt_buys = False

    def execute_signal(self, signal: Signal, verify_holding: bool = True) -> pd.DataFrame:
        """
        시그널을 실제 주문으로 실행

        블로킹 KIS 호출(주문, 필요 시 잔고·현재가 조회)을 하므로 이벤트 루프가 아니라 워커 스레드에서
        부른다. 예외를 던지지 않고 실패·생략은 모두 빈 DataFrame 으로 돌려준다. 빈 결과는
        '주문 안 됨'이 확실하다는 뜻이 아니다(타임아웃이면 실제로 체결됐을 수 있음) - 초단타는
        주문 전후 잔고를 비교해 판단한다.

        Args:
            signal: 투자 시그널
            verify_holding: 매도 전에 잔고로 보유 여부를 확인할지. 초단타 엔진처럼 호출부가 자기 매수
                수량을 추적할 때는 False (잔고 API 10초 캐시가 방금 체결을 못 봐 매도가 막히는 것 회피).

        Returns:
            주문 결과 DataFrame (실패 시 빈 DataFrame, KIS 거부면 ``attrs["error_code"]``).
            실패면 ``attrs["uncertain"]`` 이 체결됐을 수 있는지를 알려준다: True = 응답을 기다리다 끊겨 접수됐을 수
            있음(호출부가 잔고·미체결로 확인), False = 보내기 전에 멈췄거나·연결 단계에서 실패했거나·거부 응답.

        흐름:
            1. HOLD 시그널 → 무시
            2. 시그널 강도 체크
            3. 중복 주문 체크 (매수)
            4. 보유 여부 체크 (매도)
            5. 주문 파라미터 결정
            6. order_cash() 호출
        """
        # 1. HOLD 시그널 무시
        if signal.action == Action.HOLD:
            logger.info(f"HOLD 시그널 - 주문 생략: {signal.stock_name}")
            return _not_sent()

        # 2. 시그널 강도 체크
        if not signal.is_actionable():
            logger.info(f"약한 시그널 - 주문 생략: {signal} (strength < 0.5)")
            return _not_sent()

        if signal.action == Action.BUY and self.halt_buys:
            logger.warning(f"매수 중지 상태(킬 스위치) - 매수 거부: {signal.stock_name}")
            return _not_sent()

        # 3. 매수: 중복 보유 체크 (allow_duplicate_buy가 False일 때만)
        if signal.action == Action.BUY and not self.allow_duplicate_buy:
            if self.position_manager.check_duplicate(signal.stock_code):
                logger.warning(f"이미 보유 중 - 매수 생략: {signal.stock_name}")
                return _not_sent()

        # 4. 매도: 보유 여부 체크
        #    verify_holding=False: 호출부(초단타 엔진)가 자기 매수 수량을 직접 추적하는 경우.
        #    잔고 API 캐시(10초)가 방금 체결을 반영하지 못해 매도가 막히는 것을 피한다.
        if signal.action == Action.SELL and verify_holding:
            quantity = self.position_manager.get_holding_quantity(signal.stock_code)
            if quantity <= 0:
                logger.warning(f"미보유 종목 - 매도 생략: {signal.stock_name}")
                return _not_sent()

        # 5. 주문 파라미터 결정
        ord_dvsn, ord_unpr = self._determine_order_type(signal)
        ord_qty = self._calculate_quantity(signal)

        if ord_qty <= 0:
            logger.warning(f"주문 수량 0 - 주문 생략: {signal.stock_name}")
            return _not_sent()

        # 6. 주문 실행
        return self._execute_order(
            signal=signal,
            ord_dvsn=ord_dvsn,
            ord_unpr=ord_unpr,
            ord_qty=ord_qty
        )

    @staticmethod
    def _get_tick_size(price: int, etf: bool = False) -> int:
        """호가 단위 (strategy_builder.core.ticks)

        Args:
            price: 기준 가격(원).
            etf: True 면 ETF 호가 단위.

        Returns:
            호가 단위(원).
        """
        return ticks.tick_size(price, etf)

    @staticmethod
    def _round_to_tick(price: int, action: Action = Action.BUY, etf: bool = False) -> int:
        """가격을 호가단위에 맞춘다. 매수는 내림(더 낮은 가격), 매도는 올림(더 높은 가격).

        Args:
            price: 맞출 가격(원).
            action: SELL 이면 올림, 그 외는 내림.
            etf: True 면 ETF 호가 단위(ETF 에 주식 표를 쓰면 잘못된 단위로 맞춘다).

        Returns:
            호가 단위에 맞춘 가격.
        """
        return ticks.round_to_tick(price, up=action == Action.SELL, etf=etf)

    def _determine_order_type(self, signal: Signal) -> Tuple[str, str]:
        """
        시그널 강도에 따른 주문 구분 결정

        skill:
            0.8 이상: 시장가 (ord_dvsn="01", ord_unpr="0")
            그 외: 지정가 (ord_dvsn="00", ord_unpr=target_price 또는 현재가)

        target_price 가 없는 지정가는 현재가를 블로킹 조회하고, 조회 실패(0)면 시장가로 대체한다.

        Args:
            signal: 투자 시그널

        Returns:
            (ord_dvsn, ord_unpr)
        """
        if signal.is_strong():
            return (ORD_DVSN_MARKET, "0")

        # 지정가
        if signal.target_price:
            etf = ticks.is_etf_name(signal.stock_name)  # ETF 는 5원 단위 (주식 표를 쓰면 10원으로 잘못 맞춤)
            adjusted = self._round_to_tick(int(signal.target_price), signal.action, etf)
            if adjusted != int(signal.target_price):
                logger.info(
                    f"[호가단위 조정] {signal.target_price} → {adjusted} "
                    f"(tick={self._get_tick_size(int(signal.target_price), etf)})"
                )
            return (ORD_DVSN_LIMIT, str(adjusted))

        # 현재가로 지정가
        price_info = data_fetcher.get_current_price(signal.stock_code, self.env_dv)
        current_price = price_info.get("price", 0)

        if current_price <= 0:
            logger.warning(f"현재가 조회 실패 - 시장가로 대체: {signal.stock_name}")
            return (ORD_DVSN_MARKET, "0")

        adjusted = self._round_to_tick(int(current_price), signal.action, ticks.is_etf_name(signal.stock_name))
        return (ORD_DVSN_LIMIT, str(adjusted))

    def _calculate_quantity(self, signal: Signal) -> int:
        """
        주문 수량 계산

        Args:
            signal: 투자 시그널

        Returns:
            주문 수량
        """
        # 시그널에 수량이 지정된 경우
        if signal.quantity:
            return signal.quantity

        # 매도: 전량 매도
        if signal.action == Action.SELL:
            return self.position_manager.get_holding_quantity(signal.stock_code)

        # 매수: 기본 1주 (실제로는 투자금액 기반 계산 필요)
        return 1

    def _execute_order(
        self,
        signal: Signal,
        ord_dvsn: str,
        ord_unpr: str,
        ord_qty: int
    ) -> pd.DataFrame:
        """
        실제 주문 실행

        `kis_auth._url_fetch` 로 현금 주문을 POST 한다(블로킹). 성공하면 포지션·잔고 캐시를 무효화한다
        (킬 스위치가 주문 직후 옛 잔고를 보지 않도록). 인증 미완료·API 오류·예외는 모두 빈 DataFrame.

        Args:
            signal: 투자 시그널
            ord_dvsn: 주문구분
            ord_unpr: 주문단가
            ord_qty: 주문수량

        Returns:
            주문 결과 DataFrame (KIS 응답 output 1행, 실패 시 빈 DataFrame). 실패면 빈 DataFrame 의 ``attrs`` 에
            ``error_code``·``error_msg``·``uncertain``(접수됐을 수 있음) 을 담는다.
        """
        if not data_fetcher._assert_trenv_ready(f"주문 {signal.stock_code}"):
            return _not_sent()

        try:
            trenv = ka.getTREnv()

            # TR_ID 설정 (kis_auth._url_fetch 가 모의투자 인증 상태면 T→V 로 자동 변환하지만,
            # env_dv 와 인증 환경이 어긋나지 않도록 여기서도 명시한다)
            is_buy = signal.action == Action.BUY
            is_real = data_fetcher.is_real_env(self.env_dv)
            tr_id = data_fetcher.tr_id_for(kis_tr.order_tr(is_buy, is_real), self.env_dv)  # 예전/새 TR_ID (.env)

            params = {
                **data_fetcher.account_params(trenv),
                "PDNO": signal.stock_code,
                "ORD_DVSN": ord_dvsn,
                "ORD_QTY": str(ord_qty),
                "ORD_UNPR": ord_unpr,
                **kis_tr.order_extra(is_buy, is_real),
            }

            ord_type_name = "시장가" if ord_dvsn == ORD_DVSN_MARKET else "지정가"
            logger.info(
                f"주문 실행: {signal.stock_name} "
                f"{signal.action.value.upper()} "
                f"{ord_qty}주 @ {ord_unpr}원 ({ord_type_name}, ord_dvsn={ord_dvsn}, "
                f"tr_id={tr_id}, env_dv={self.env_dv})"
            )
            logger.debug(f"주문 파라미터: {params}")

            res = ka._url_fetch(ORDER_CASH_URL, tr_id, "", params, postFlag=True)

            if res.isOK():
                result = pd.DataFrame([res.getBody().output])
                logger.info(f"주문 성공: {result.to_dict(orient='records')}")

                # 포지션/잔고 캐시 갱신
                self.position_manager.refresh()

                return result

            logger.error(
                f"주문 실패: {signal.stock_name} "
                f"[{res.getErrorCode()}] {res.getErrorMessage()}"
            )
            # 실행기는 종목 스레드들이 공유하므로 마지막 오류를 속성에 두지 않고 결과에 담아 돌려준다.
            # 서버 응답(거부)이면 처리되지 않았고, 응답을 기다리다 끊긴 경우(sent=None)만 접수됐을 수 있다
            failed = pd.DataFrame()
            failed.attrs.update(error_code=str(res.getErrorCode() or ""), error_msg=str(res.getErrorMessage() or ""),
                                uncertain=getattr(res, "sent", True) is None)
            return failed

        except Exception:
            logger.exception(f"주문 실행 에러: {signal.stock_name}")
            failed = pd.DataFrame()
            failed.attrs.update(uncertain=True)  # 어디서 멈췄는지 모름 - 접수됐을 수 있다고 본다
            return failed


def _not_sent() -> pd.DataFrame:
    """보내기 전에 멈춘 주문의 빈 결과 (체결됐을 리 없음 - ``attrs["uncertain"] = False``)."""
    failed = pd.DataFrame()
    failed.attrs.update(uncertain=False)
    return failed

