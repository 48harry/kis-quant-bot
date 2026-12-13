"""
실시간 호가 관리 모듈 (REST 폴링 기반)

Note:
    KIS 실시간 웹소켓(H0STASP0) 연동은 아직 미구현이다. 현재는 REST 호가 API를
    `poll_interval` 초마다 호출해 구독 클라이언트에 전달하는 방식으로 실시간을
    흉내낸다. REST 호출은 블로킹이므로 워커 스레드(asyncio.to_thread)에서 실행해
    이벤트 루프를 막지 않는다.

    클라이언트는 `async send_json(dict)` 메서드만 구현하면 된다 (OrderbookClient).
"""

import asyncio
import logging
import time
from datetime import datetime
from typing import Any, Dict, Optional, Protocol, Set

from strategy_builder.core import data_fetcher

logger = logging.getLogger(__name__)

# 클라이언트 전송이 이 횟수만큼 연속 실패하면 구독을 해제한다 (일시적 오류로 감시가 끊기지 않도록)
MAX_CONSECUTIVE_FAILURES = 3
# 시세 조회가 연속 실패하면 주기를 두 배씩 늘리는 최대 배수 (끊긴 동안 종목마다 초당 한 번씩 실패 요청을 쌓지 않게)
POLL_BACKOFF_MAX_MULT = 5


def poll_wait(interval: float, fails: int) -> float:
    """연속 조회 실패 수에 따른 다음 조회까지의 주기 (0·1회는 평소 주기, 이후 두 배씩, 최대 POLL_BACKOFF_MAX_MULT 배).

    Args:
        interval: 평소 폴링 주기(초).
        fails: 연속 조회 실패 수.

    Returns:
        주기(초).
    """
    return float(interval * min(POLL_BACKOFF_MAX_MULT, 2 ** max(0, fails - 1)))


class OrderbookClient(Protocol):
    """구독 클라이언트 인터페이스"""

    async def send_json(self, data: Dict[str, Any]) -> None:
        """호가 payload 한 건을 받는다 (`_build_payload` 형식).

        이벤트 루프에서 await 된다. 예외를 던지면 연속 실패로 세고,
        `MAX_CONSECUTIVE_FAILURES` 회 연속이면 구독이 해제된다.

        Args:
            data: {"type", "stock_code", "timestamp", "data": {호가·fetch_ms}} 형태의 dict.
        """
        ...


class OrderbookWebSocketManager:
    """
    실시간 호가 관리자 (polling mode)

    사용 순서: start() → subscribe_orderbook() … → unsubscribe_orderbook() → stop()
    """

    def __init__(self, env_dv: str = "demo", poll_interval: float = 1.0) -> None:
        """
        Args:
            env_dv: 환경 구분 (real/demo 또는 prod/vps) - 호가 조회에 사용
            poll_interval: 호가 폴링 주기(초)
        """
        self.env_dv = env_dv
        self.poll_interval = poll_interval
        self.subscriptions: Dict[str, Set[Any]] = {}  # {stock_code: {client}}
        self.polling_tasks: Dict[str, asyncio.Task[None]] = {}  # {stock_code: task}
        self._failures: Dict[int, int] = {}  # {id(client): 연속 전송 실패 횟수}
        self.running = False

    async def start(self) -> None:
        """관리자 시작. start() 이전에 등록된 구독이 있으면 폴링을 시작한다."""
        if self.running:
            return
        self.running = True
        for stock_code in self.subscriptions:
            self._ensure_polling(stock_code)
        logger.info("Orderbook Manager 시작 (polling mode, %.1fs, env=%s)", self.poll_interval, self.env_dv)

    async def stop(self) -> None:
        """모든 폴링 태스크를 취소하고 구독을 정리한다."""
        self.running = False
        tasks = list(self.polling_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.polling_tasks.clear()
        self.subscriptions.clear()
        logger.info("Orderbook Manager 종료")

    async def subscribe_orderbook(self, stock_code: str, client_ws: OrderbookClient) -> None:
        """
        실시간 호가 구독

        Args:
            stock_code: 종목코드
            client_ws: send_json(dict) 를 구현한 클라이언트
        """
        clients = self.subscriptions.setdefault(stock_code, set())
        clients.add(client_ws)
        logger.info("클라이언트 추가: %s (총 %d)", stock_code, len(clients))
        if self.running:
            self._ensure_polling(stock_code)
        else:
            logger.warning("Manager 미시작 상태 - start() 호출 시 폴링이 시작됩니다: %s", stock_code)

    async def unsubscribe_orderbook(self, stock_code: str, client_ws: OrderbookClient) -> None:
        """구독 해제. 구독자가 없어지면 해당 종목 폴링을 중단한다.

        폴링 루프 자신이 (연속 전송 실패로) 호출할 수도 있어서, 현재 태스크는 취소하지 않고
        루프 조건(`stock_code in subscriptions`)으로 빠져나가게 한다.

        Args:
            stock_code: 종목코드
            client_ws: 구독 때 넘긴 클라이언트 (미등록이면 무시)
        """
        clients = self.subscriptions.get(stock_code)
        if clients is None:
            return

        clients.discard(client_ws)
        logger.info("클라이언트 제거: %s (남은 %d)", stock_code, len(clients))

        if not clients:
            task = self.polling_tasks.pop(stock_code, None)
            if task is not None and task is not asyncio.current_task():
                task.cancel()
            del self.subscriptions[stock_code]
            logger.info("호가 구독 해제: %s", stock_code)

    def _ensure_polling(self, stock_code: str) -> None:
        """종목 폴링 태스크가 없으면(또는 끝났으면) 생성. 실행 중인 이벤트 루프 안에서 불러야 한다.

        Args:
            stock_code: 종목코드
        """
        task = self.polling_tasks.get(stock_code)
        if task is None or task.done():
            self.polling_tasks[stock_code] = asyncio.create_task(
                self._polling_loop(stock_code), name=f"orderbook-poll-{stock_code}"
            )
            logger.info("호가 구독 시작 (polling): %s", stock_code)

    @staticmethod
    def _build_payload(stock_code: str, orderbook: Dict[str, Any]) -> Dict[str, Any]:
        """`get_orderbook` 결과를 클라이언트 전송용 payload 로 감싼다.

        Args:
            stock_code: 종목코드
            orderbook: `data_fetcher.get_orderbook` 이 돌려준 호가 dict (비어 있지 않아야 함).

        Returns:
            {"type": "orderbook", "stock_code", "timestamp", "data": {...}} dict.
            없는 키는 None/빈 리스트/0 으로 채운다.
        """
        return {
            "type": "orderbook",
            "stock_code": stock_code,
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "data": {
                "current_price": orderbook.get("current_price"),
                "ask_prices": orderbook.get("ask_prices", []),
                "ask_volumes": orderbook.get("ask_volumes", []),
                "bid_prices": orderbook.get("bid_prices", []),
                "bid_volumes": orderbook.get("bid_volumes", []),
                "total_ask_volume": orderbook.get("total_ask_volume", 0),
                "total_bid_volume": orderbook.get("total_bid_volume", 0),
            },
        }

    async def _polling_loop(self, stock_code: str) -> None:
        """
        호가 폴링 루프 (REST API 주기 호출, 워커 스레드에서 실행).

        poll_interval 은 "대기 시간"이 아니라 "주기"다. 조회·처리에 걸린 시간을 빼고 남은 만큼만
        기다린다 (예전엔 조회+처리+1초 대기라 실제 간격이 2초 이상 벌어졌다).

        조회 실패(빈 dict)면 그 주기는 건너뛰고, 연속으로 실패하면 주기를 늘린다(`poll_wait`, 성공하면 원래대로).
        폴링·전송 예외는 로그만 남기고 계속 돈다 - 예외 한 번으로 종목 감시가 영구 중단되지 않게.
        취소(CancelledError)만 전파한다.

        Args:
            stock_code: 종목코드
        """
        fails = 0
        while self.running and stock_code in self.subscriptions:
            cycle_start = time.monotonic()
            try:
                t0 = time.monotonic()
                orderbook = await asyncio.to_thread(
                    data_fetcher.get_orderbook, stock_code, self.env_dv
                )
                fetch_ms = round((time.monotonic() - t0) * 1000)
                fails = 0 if orderbook else fails + 1
                if orderbook:
                    payload = self._build_payload(stock_code, orderbook)
                    payload["data"]["fetch_ms"] = fetch_ms
                    for client_ws in list(self.subscriptions.get(stock_code, ())):
                        try:
                            await client_ws.send_json(payload)
                            self._failures.pop(id(client_ws), None)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            n = self._failures.get(id(client_ws), 0) + 1
                            self._failures[id(client_ws)] = n
                            if n >= MAX_CONSECUTIVE_FAILURES:
                                logger.exception("클라이언트 전송 %d회 연속 실패 (%s) - 구독 해제", n, stock_code)
                                self._failures.pop(id(client_ws), None)
                                await self.unsubscribe_orderbook(stock_code, client_ws)
                            else:
                                logger.exception("클라이언트 전송 실패 %d/%d (%s)", n, MAX_CONSECUTIVE_FAILURES, stock_code)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("폴링 에러 (%s)", stock_code)

            # 주기 유지: 이미 쓴 시간을 뺀 만큼만 대기 (이미 넘겼으면 0초 - 이벤트 루프에 양보만)
            elapsed = time.monotonic() - cycle_start
            await asyncio.sleep(max(0.0, poll_wait(self.poll_interval, fails) - elapsed))


# 글로벌 관리자 인스턴스 (프로세스당 1개)
_ws_manager: Optional[OrderbookWebSocketManager] = None


def get_ws_manager(env_dv: Optional[str] = None, poll_interval: float = 1.0) -> OrderbookWebSocketManager:
    """
    관리자 싱글톤 반환

    Args:
        env_dv: 최초 생성 시 사용할 환경 구분 (기본 demo). 이미 생성된 경우 무시된다.
        poll_interval: 최초 생성 시 폴링 주기(초)

    Returns:
        프로세스 공용 `OrderbookWebSocketManager`. 다른 env_dv 로 다시 부르면 경고만 하고
        기존 인스턴스를 돌려준다(프로세스당 계좌 1개 구조).
    """
    global _ws_manager

    if _ws_manager is None:
        _ws_manager = OrderbookWebSocketManager(env_dv=env_dv or "demo", poll_interval=poll_interval)
    elif env_dv is not None and env_dv != _ws_manager.env_dv:
        logger.warning(
            "이미 생성된 Orderbook Manager(env=%s) 재사용 - 요청한 env=%s 무시",
            _ws_manager.env_dv, env_dv,
        )

    return _ws_manager
