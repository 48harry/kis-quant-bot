"""
봇 실행 제어 - 대시보드 서버의 이벤트 루프 위에서 main.run_bot 을 asyncio 태스크로 돌린다.

봇의 블로킹 KIS 호출은 이미 asyncio.to_thread 로 빠져 있어 서버 응답을 막지 않는다.
이 모듈이 직접 하는 KIS 호출(인증·계좌·후보 시세·수동 킬 스위치)도 모두 asyncio.to_thread 로 돌린다.
봇 상태는 봇 코드가 BOT_STATE 에 쓰고, 여기서는 시작·정지·설정 변경 이벤트만 남긴다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import date, datetime
from typing import Any, Dict, List, Optional

import main as bot
import kis_auth as ka
from strategy_builder.core import data_fetcher
from strategy_builder.runtime import BOT_STATE, BotSettings, alloc_runner
from strategy_builder.runtime.alloc_state import AllocState
from strategy_builder.runtime.logfiles import DailyJsonlWriter, data_retention_days, resolve_log_dir
from strategy_builder.runtime.overnight import OvernightState
from strategy_builder.runtime.universe import catalog_codes

logger = logging.getLogger("dashboard")

ACCOUNT_CACHE_SEC = 10
QUOTES_CACHE_SEC = 60  # 후보 ETF 시세 캐시(초)
SETTINGS_EVENT_MAX_ITEMS = 5  # 설정 변경 이벤트에 적는 바뀐 항목 수 (나머지는 '외 N개', 로그에는 전부)
# 정지 요청 뒤 기다리는 시간 = 처리 중 틱 대기(main.INFLIGHT_WAIT_SEC) + 이만큼 (그 뒤 정리: 남은 포지션 확인·보고서).
# 처리 중 틱 대기보다 짧으면 주문·체결 확인 도중에 취소돼 남은 포지션 기록이 끊긴다
STOP_GRACE_SEC = 20.0


def _write_overnight_record(kind: str, **data: Any) -> None:
    """오늘 overnight-날짜.jsonl 에 한 줄 (실행기 기록과 같은 모양: ts·kind·값). 쓰기 실패는 경고만 - 상태 파일이 기준이다."""
    writer = DailyJsonlWriter(resolve_log_dir(), "overnight", data_retention_days())
    try:
        writer.write_line(json.dumps({"ts": datetime.now().isoformat(timespec="seconds"), "kind": kind, **data},
                                     ensure_ascii=False))
    except OSError as e:
        logger.warning("오버나잇 %s 기록 실패: %s", kind, e)
    finally:
        writer.close()


class BotController:
    """대시보드 프로세스 하나(=계좌 하나)의 봇 실행·설정·계좌 조회 제어.

    봇은 서버 이벤트 루프 위의 asyncio 태스크(``main.run_bot(stop_event, daily=True)``)로 돈다.
    같은 계좌에 봇이 두 개 뜨지 않도록 태스크는 하나만 유지한다. 계좌 조회는 10초,
    후보 시세는 60초 캐시한다.
    """

    def __init__(self, settings: BotSettings) -> None:
        """설정을 보관하고 즉시 main 모듈 전역에 적용한다 (봇은 시작하지 않음).

        Args:
            settings: 계좌 프로필에서 읽은 운영 설정.
        """
        self.settings = settings
        self._task: Optional[asyncio.Task[None]] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._account_cache: Optional[tuple[float, Dict[str, Any]]] = None
        self._quotes_cache: Optional[tuple[float, Dict[str, Any]]] = None
        self._auth_lock = asyncio.Lock()
        self.last_kill_failed: List[str] = []  # 마지막 수동 킬 스위치에서 팔지 못한 종목 (API 응답에 표시)
        settings.apply(bot)

    # -- 상태 ---------------------------------------------------------------

    @property
    def running(self) -> bool:
        """봇 태스크가 있고 아직 끝나지 않았으면 True."""
        return self._task is not None and not self._task.done()

    @property
    def env_dv(self) -> str:
        """봇 거래 환경 (main.ENV_DV - 'demo'/'real' 등, 서버 기동 시 KIS_ENV 로 고정)."""
        return bot.ENV_DV

    @property
    def is_real(self) -> bool:
        """실전 계좌 여부 (data_fetcher.is_real_env 로 판별 - 실전 확인 문구 검사의 기준)."""
        return data_fetcher.is_real_env(bot.ENV_DV)

    # -- 시작/정지 -----------------------------------------------------------

    async def start(self) -> None:
        """현재 설정을 다시 적용하고 봇 태스크를 만든다 (즉시 반환, 실행은 백그라운드).

        실전 확인 문구 검사는 호출하는 API 쪽에서 한다.

        Raises:
            RuntimeError: 이미 실행 중일 때.
        """
        if self.running:
            raise RuntimeError("이미 실행 중입니다")
        self.settings.apply(bot)
        self._stop_event = asyncio.Event()
        BOT_STATE.add_event("system", "대시보드에서 봇 시작")
        self._task = asyncio.create_task(self._run(self._stop_event), name="trading-bot")

    async def _run(self, stop_event: asyncio.Event) -> None:
        """봇 태스크 본체. run_bot 의 예외를 BOT_STATE 오류 상태·이벤트로 바꿔 서버가 죽지 않게 한다.

        취소(CancelledError)는 'stopped' 상태로 기록한 뒤 다시 던진다.

        Args:
            stop_event: 정지 요청 신호 (stop() 이 set).
        """
        try:
            await bot.run_bot(stop_event, daily=True)
        except asyncio.CancelledError:
            BOT_STATE.set_status("stopped", "강제 취소")
            raise
        except SystemExit as e:
            logger.error("봇 종료: %s", e)
            BOT_STATE.set_status("error", str(e))
            BOT_STATE.add_event("error", str(e))
        except Exception as e:
            logger.exception("봇 실행 오류")
            BOT_STATE.set_status("error", f"{type(e).__name__}: {e}")
            BOT_STATE.add_event("error", f"봇 실행 오류: {e}")

    async def stop(self, timeout: Optional[float] = None) -> None:
        """stop_event 로 정지를 요청하고 끝날 때까지 기다린다. 실행 중이 아니면 아무 것도 안 한다.

        timeout 안에 끝나지 않으면 태스크를 취소하고 최대 5초 더 기다린다(세션 정리가 돌도록 - 취소돼도 세션은 남은
        포지션 보고까지 마친다). 그래도 안 끝나면 오류 로그·이벤트를 남긴다(계좌 확인 필요). 보유 포지션은 청산하지 않는다.

        Args:
            timeout: 정상 정지를 기다릴 최대 초. None 이면 처리 중 틱 대기(main.INFLIGHT_WAIT_SEC) + STOP_GRACE_SEC.
        """
        if not self.running:
            return
        if timeout is None:
            timeout = bot.INFLIGHT_WAIT_SEC + STOP_GRACE_SEC
        BOT_STATE.add_event("system", "대시보드에서 봇 정지 요청")
        assert self._stop_event is not None and self._task is not None
        self._stop_event.set()
        try:
            await asyncio.wait_for(asyncio.shield(self._task), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning("봇이 %.0f초 안에 정지하지 않아 취소합니다", timeout)
            self._task.cancel()
            try:  # 취소가 실제로 끝나야 세션 정리(폴링 중지·알림)가 돈다
                await asyncio.wait_for(self._task, timeout=5)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
            except Exception:
                logger.exception("봇 취소 중 오류")
            if not self._task.done():
                logger.error("봇 작업이 취소 후에도 끝나지 않았습니다 - 계좌를 확인하세요")
                BOT_STATE.add_event("error", "봇 정지 실패: 작업이 끝나지 않음 (계좌 확인 필요)")

    # -- 설정 ---------------------------------------------------------------

    def update_settings(self, new: BotSettings) -> bool:
        """저장·적용. 실행 중 재시작이 필요한 변경이면 True

        검증·실전 상한 확인은 호출하는 API 가 먼저 한다. 파일 저장 후 main 전역에 적용하므로
        매 틱 전역을 읽는 값은 운영 중에도 즉시 반영된다.

        Args:
            new: 검증을 마친 새 설정.

        Returns:
            봇이 실행 중이고 관심종목·검토기 등 세션 시작 시에만 읽는 항목이 바뀌었으면 True.

        Raises:
            OSError: 설정 파일 저장 실패(잠김 등). 이때 적용되지 않는다.
        """
        restart = self.running and new.diff_requires_restart(self.settings)
        changes = new.changes_from(self.settings)
        new.save()
        new.apply(bot)
        self.settings = new
        # 무엇을 바꿨는지 남긴다 (예전엔 '설정 변경' 만 남아 장 마감 분석에서 바뀐 값을 알 수 없었다). 이벤트는 앞 몇 개만
        logger.info("설정 변경: %s", "; ".join(changes) or "바뀐 항목 없음")
        shown = ", ".join(changes[:SETTINGS_EVENT_MAX_ITEMS]) or "바뀐 항목 없음"
        if len(changes) > SETTINGS_EVENT_MAX_ITEMS:
            shown += f" 외 {len(changes) - SETTINGS_EVENT_MAX_ITEMS}개"
        BOT_STATE.add_event("system", "설정 변경" + (" (재시작 후 적용 항목 있음)" if restart else "") + f": {shown}")
        return restart

    # -- 계좌 조회 -----------------------------------------------------------

    async def _ensure_auth(self) -> None:
        """KIS 인증이 안 돼 있으면 한 번만 인증한다 (락으로 동시 발급 방지, asyncio.to_thread).

        ka.auth 는 토큰 발급 시 KIS 알림톡을 보낼 수 있으므로 이미 인증돼 있으면 부르지 않는다.

        Raises:
            RuntimeError: 인증 실패.
        """
        trenv = ka.getTREnv()
        if getattr(trenv, "my_url", None):
            return
        async with self._auth_lock:
            if getattr(ka.getTREnv(), "my_url", None):
                return
            ok = await asyncio.to_thread(ka.auth, bot._svr_for_env(bot.ENV_DV))
            if not ok:
                raise RuntimeError("KIS 인증 실패")

    async def account(self, force: bool = False) -> Dict[str, Any]:
        """예수금·보유 종목·미체결 주문을 조회한다 (10초 캐시, KIS 호출은 asyncio.to_thread).

        Args:
            force: True 면 캐시를 무시한다.

        Returns:
            ``{deposit, holdings, pending, pending_ok, fetched_at}`` (AccountResponse 모양).

        Raises:
            RuntimeError: 인증 실패, 또는 예수금·잔고 조회 실패(보유 없음으로 오인하지 않게).
        """
        now = time.monotonic()
        if not force and self._account_cache and now - self._account_cache[0] < ACCOUNT_CACHE_SEC:
            return self._account_cache[1]
        await self._ensure_auth()
        env = bot.ENV_DV

        def fetch() -> Dict[str, Any]:
            """워커 스레드에서 도는 블로킹 계좌 조회."""
            deposit = data_fetcher.get_deposit(env)
            holdings = data_fetcher.get_holdings_checked(env)
            if holdings is None or not deposit:
                # 조회 실패를 '보유 없음'으로 보여주면 실전에서 잘못 판단한다 → 오류로 돌려 화면이 이전 값을 유지
                raise RuntimeError("계좌 조회 실패 (KIS 응답 없음) - 잠시 후 다시 시도합니다")
            pending, pending_ok = data_fetcher.get_pending_orders(env)
            return {
                "deposit": deposit,
                "holdings": [] if holdings.empty else holdings.to_dict("records"),
                "pending": [] if pending.empty else pending.to_dict("records"),
                "pending_ok": pending_ok,
                "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }

        data = await asyncio.to_thread(fetch)  # 실패(예수금·잔고 없음)는 fetch 가 예외로 알리므로 여기까지 오면 성공
        self._account_cache = (now, data)
        return data

    # -- 관심종목 후보 시세 -------------------------------------------------

    async def universe_quotes(self, force: bool = False) -> Dict[str, Any]:
        """후보 ETF 현재가·등락률·거래대금 (사용자가 버튼을 누를 때만, 60초 캐시)

        후보 목록(약 20종목)마다 KIS 현재가를 한 번씩 조회한다(asyncio.to_thread, rate limit 은
        kis_auth 가 처리). 조회에 실패한 종목은 빠지며, 하나도 못 받으면 캐시하지 않는다.

        Args:
            force: True 면 캐시를 무시한다.

        Returns:
            ``{quotes: {code: {price, change_rate, trade_value, volume}}, fetched_at}``.

        Raises:
            RuntimeError: KIS 인증 실패.
        """
        now = time.monotonic()
        if not force and self._quotes_cache and now - self._quotes_cache[0] < QUOTES_CACHE_SEC:
            return self._quotes_cache[1]
        await self._ensure_auth()
        env = bot.ENV_DV

        def fetch() -> Dict[str, Any]:
            """워커 스레드에서 도는 블로킹 후보 시세 조회."""
            out: Dict[str, Any] = {}
            for code in catalog_codes():
                q = data_fetcher.get_current_price(code, env)
                if q:
                    out[code] = {"price": q.get("price"), "change_rate": q.get("change_rate"),
                                 "trade_value": q.get("trade_value"), "volume": q.get("volume")}
            return out

        quotes = await asyncio.to_thread(fetch)
        data = {"quotes": quotes, "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        if quotes:
            self._quotes_cache = (now, data)
        return data

    # -- 자산배분 재개 ---------------------------------------------------------

    async def resume_alloc(self) -> float:
        """자산배분 낙폭 정지를 풀고 고점을 지금 자산(총평가 − 대상 밖 보유)으로 다시 잡는다 (봇은 시작하지 않음).

        Returns:
            새 고점(원).

        Raises:
            RuntimeError: 인증 실패 또는 계좌 조회 실패 (상태는 바꾸지 않는다).
        """
        await self._ensure_auth()
        broker = alloc_runner.KisAllocBroker(bot.ENV_DV, bot.OrderExecutor(env_dv=bot.ENV_DV))
        acct = await asyncio.to_thread(broker.account)
        if acct is None:
            raise RuntimeError("계좌 조회 실패 (KIS 응답 없음) - 잠시 후 다시 시도하세요")
        state = await asyncio.to_thread(AllocState().load)
        # 고점은 세션과 같은 대상 종목으로 잰다 - 뉴스 끔이면 위성 보유는 대상 밖 (아니면 재개 직후 낙폭이 생긴다)
        flag = self.settings.news_enabled
        runner = alloc_runner.AllocRunner(broker, self.settings.alloc_params(), self.settings.alloc_limits(), state,
                                          news_enabled=flag)
        runner.news_enabled = flag  # 고점을 새로 잡으니 예전 고점을 잰 설정이 아니라 지금 설정으로 잰다
        peak = runner.equity(acct)
        await asyncio.to_thread(state.resume, peak, date.today().isoformat(), flag)
        self._account_cache = None
        BOT_STATE.add_event("system", f"자산배분 재개 - 고점 {peak:,.0f}원으로 다시 시작 (봇은 따로 시작)", notify=True)
        if BOT_STATE.status == "drawdown_halt":
            BOT_STATE.set_status("stopped", "자산배분 재개 - 봇 시작 가능")
        return peak

    async def resume_overnight(self) -> float:
        """오버나잇 낙폭 정지를 풀고 지금 누적 손익을 새 고점으로 잡는다 (KIS 호출 없음, 봇은 시작하지 않음).

        정지 사유·새 고점을 오늘 overnight-날짜.jsonl 에 `resume` 줄로 남기고(보고서 '오버나잇' 절), 화면 스냅샷도 바로
        고친다 (다음 세션까지 정지 칩·재개 버튼이 남지 않게).

        Returns:
            새 고점(누적 손익, 원).

        Raises:
            ValueError: 상태 파일이 깨짐(덮어쓰지 않는다)·정지 중이 아님(고점을 다시 잡으면 지금 낙폭이 지워진다)·
                상태 파일 저장 실패(다음 세션이 정지로 읽는다 - 성공으로 알리지 않는다).
        """
        state = await asyncio.to_thread(OvernightState().load)
        if state.broken:
            raise ValueError("상태 파일이 깨져 재개할 수 없습니다 - 파일을 고치거나 지우세요")
        if not state.halted:
            raise ValueError("오버나잇이 낙폭 한도로 정지돼 있지 않습니다 - 재개할 것이 없습니다")
        reason = state.halt_reason
        try:
            peak = await asyncio.to_thread(state.resume)
        except OSError as e:
            raise ValueError(f"상태 파일을 저장하지 못해 재개하지 않았습니다 - {e}") from e
        await asyncio.to_thread(_write_overnight_record, "resume", peak_pnl=round(peak), reason=reason)
        BOT_STATE.update_overnight(halted=False, halt_reason="", peak_pnl=round(peak), drawdown=0.0)
        BOT_STATE.add_event("system", f"오버나잇 재개 - 누적 {peak:+,.0f}원을 새 고점으로 (봇은 따로 시작)", notify=True)
        return peak

    # -- 수동 킬 스위치 -------------------------------------------------------

    async def manual_kill_switch(self) -> str:
        """운영 중이면 세션 킬 스위치를, 아니면 일회용 킬 스위치로 전량 매도

        실제 매도 주문이 나간다('전량매도' 확인 문구 검사는 API 쪽). 발동은 asyncio.to_thread 로
        실행하고, 끝나면 계좌 캐시를 비운다. 팔지 못한 종목은 ``last_kill_failed`` 에 남긴다.
        세션 밖(장 시작 대기·장 마감 뒤 다음 날 대기)에서 누르면 종료 신호를 볼 세션이 없으므로, 봇이 돌고 있으면
        직접 멈추고 '킬 스위치 정지' 상태로 둔다 (예전엔 다음 날 정상 매매했다).

        Returns:
            ``"triggered"`` 또는 이미 발동된 세션이면 ``"already_triggered"``.

        Raises:
            RuntimeError: 봇이 멈춰 있고 KIS 인증에 실패했을 때.
        """
        ks = bot.get_active_kill_switch()
        standalone = ks is None
        if standalone:
            await self._ensure_auth()
            ks = bot.KillSwitch(bot.OrderExecutor(env_dv=bot.ENV_DV))
        done = await asyncio.to_thread(ks.trigger_manual, "대시보드 수동 발동")
        self.last_kill_failed = list(getattr(ks, "last_failed", None) or [])
        self._account_cache = None
        if standalone and self.running:
            await self.stop()
            BOT_STATE.set_status("kill_switch", "킬 스위치 발동 (세션 밖) - 계좌 확인 후 수동 재시작")
            BOT_STATE.add_event("system", "세션 밖 수동 킬 스위치 - 봇을 멈췄습니다")
        return "triggered" if done else "already_triggered"
