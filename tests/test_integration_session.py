"""
하루 매매 세션 전체를 네트워크 없이 돌리는 통합 테스트.

run_session 을 그대로 실행하되 외부 경계만 가짜로 바꾼다:
- 장 시간(main.is_market_open): 준비한 틱이 남아 있는 동안만 '장중'
- 호가(data_fetcher.get_orderbook): 종목별로 준비한 가격열을 순서대로 (조회마다 가짜 시계 +1초)
- 잔고·예수금·매수가능·분봉: FakeBroker 가 주문 결과로 보유 수량을 갱신
- 주문(OrderExecutor._execute_order): 기록만 하고 접수 성공 응답
- 대기(main._sleep_or_stop): 짧게. main 로거 메시지는 목록에 모아 확인

폴링 매니저·SignalClient·킬 스위치·ScalpEngine·OrderExecutor.execute_signal·PositionManager·틱 기록·
세션 정리·일일 보고서는 실제 코드가 돈다.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
import threading
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

import pandas as pd
import pytest

import main
from strategy_builder.core import data_fetcher, websocket_manager
from strategy_builder.core.order_executor import OrderExecutor
from strategy_builder.core.signal import Action, Signal
from strategy_builder.runtime import BOT_STATE, session_watch
from strategy_builder.runtime.logfiles import resolve_log_dir
from strategy_builder.strategies import ScalpEngine, ScalpParams

T0 = datetime(2026, 9, 29, 10, 0, 0).timestamp()
PARAMS = ScalpParams(fast_sec=5, slow_sec=20, breakout_sec=20, trend_sec=0, min_imbalance=0,
                     order_amount=1_000_000, take_profit_pct=0.3, stop_loss_pct=0.2, trailing_pct=0.1,
                     trail_activate_pct=0.15, max_hold_sec=120, cooldown_sec=10, max_spread_pct=1.0)
NAMES = {"069500": "KODEX 200", "114800": "KODEX 인버스"}

# 정방향: 워밍업 → 돌파 매수(9주) → 보유 → +0.36% 익절 → 고점 아래 횡보
LONG = [110_000] * 26 + [110_100] + [110_100] * 20 + [110_500] + [110_300] * 8
# 인버스: 정방향 보유 중에 돌파 → 짝 종목 보유로 차단 → 횡보 (새 고가 없음)
INVERSE = [1_000] * 32 + [1_005] + [1_005] * 23


class FakeBroker:
    """호가 대본·가짜 시계·계좌(보유 수량)·주문 기록을 가진 가짜 증권사 (스레드 안전).

    주문 결과 흉내 (order_modes 에 (종목, 방향) → 결과 목록을 넣으면 그 주문들에 차례로 적용, 없으면 "ok"):
        ok              접수 성공 응답 + 즉시 체결
        timeout_filled  응답은 타임아웃(결과 불명)인데 실제로는 체결
        timeout_none    응답은 타임아웃이고 체결도 안 됨 (미체결 주문도 없음)
        timeout_open    응답은 타임아웃, 미체결 주문으로 남음 - release_open() 이나 open_fill_at 틱에 체결
        reject          확정 거부 응답 (체결 안 됨)
    fail_holdings: 다음 n 번의 잔고 조회를 실패(None)로. fail_holdings_after_order: 주문마다 그 값으로 다시 채운다.
    """

    def __init__(self, scripts: Dict[str, List[Optional[int]]], deposit: Optional[Callable[["FakeBroker"], int]] = None,
                 pos: Optional[Dict[str, int]] = None):
        self.scripts = {c: list(s) for c, s in scripts.items()}
        self.served = {c: 0 for c in scripts}
        self.pos: Dict[str, int] = {c: 0 for c in scripts}
        self.pos.update(pos or {})
        self.orders: List[tuple] = []
        self.clock = T0
        self.market_checks = 0
        self.lock = threading.Lock()
        self.deposit = deposit or (lambda b: 10_000_000)
        self.on_tick: Optional[Callable[[str, int], None]] = None  # (code, index) 훅
        self.order_modes: Dict[tuple, List[str]] = {}
        self.fail_holdings = 0
        self.fail_holdings_after_order = 0
        self.fail_holdings_after_side: Dict[tuple, int] = {}  # (종목, 방향) 주문 뒤에만 잔고 조회 실패 횟수
        self.holdings_calls = 0
        self.open_orders: List[Dict[str, Any]] = []
        self.pending_ok = True  # 미체결 조회 API 성공 여부
        self.open_fill_at: Optional[int] = None  # 이 틱 번호(종목별 served)에 남은 미체결 주문을 체결
        self.last_px: Dict[str, int] = {}  # 종목별 마지막 시세 (체결가로 쓴다)
        self.fills: List[Dict[str, Any]] = []  # 장 마감 체결 내역 조회가 돌려줄 체결 (data_fetcher.get_daily_fills 모양)
        self.fills_ok = True  # 체결 내역 조회 성공 여부

    # -- 시세 --------------------------------------------------------------
    def get_orderbook(self, code: str, env: str) -> Dict[str, Any]:
        with self.lock:
            script = self.scripts[code]
            if not script:
                return {}
            px = script.pop(0)
            self.served[code] += 1
            idx = self.served[code]
            self.clock += 1.0
        if self.open_fill_at is not None and idx >= self.open_fill_at:
            self.release_open()
        if self.on_tick:
            self.on_tick(code, idx)
        if px is None:  # 대본의 None = 시세 조회 실패 (네트워크 끊김)
            return {}
        with self.lock:
            self.last_px[code] = px
        spread = 5 if px > 10_000 else 1
        return {"current_price": px, "bid_prices": [px - spread], "ask_prices": [px + spread],
                "total_bid_volume": 100, "total_ask_volume": 100}

    def is_market_open(self, now: Optional[datetime] = None) -> bool:
        with self.lock:
            self.market_checks += 1
            if self.market_checks > 20_000:  # 안전장치: 테스트가 멈추지 않게
                return False
            return any(self.scripts.values())

    # -- 계좌 --------------------------------------------------------------
    def holdings(self, env: str = "demo", fresh: bool = False) -> Optional[pd.DataFrame]:
        with self.lock:
            self.holdings_calls += 1
            if self.fail_holdings > 0:
                self.fail_holdings -= 1
                return None
            rows = [{"stock_code": c, "stock_name": NAMES.get(c, c), "quantity": q, "eval_amount": q * 1000}
                    for c, q in self.pos.items() if q > 0]
        return pd.DataFrame(rows, columns=["stock_code", "stock_name", "quantity", "eval_amount"])

    def get_deposit(self, env: str) -> Dict[str, int]:
        return {"total_eval": self.deposit(self)}

    def pending_orders(self, env: str = "demo") -> tuple:
        with self.lock:
            if not self.pending_ok:
                return pd.DataFrame(), False
            return pd.DataFrame([dict(o) for o in self.open_orders]), True

    def daily_fills(self, env: str = "demo", day=None) -> Optional[Dict[str, Any]]:
        """장 마감 체결 내역 (실패면 None)."""
        with self.lock:
            if not self.fills_ok:
                return None
            return {"fills": [dict(f) for f in self.fills],
                    "summary": {"fees_est": 0, "ccld_amt": sum(f["amount"] for f in self.fills)}}

    def release_open(self) -> None:
        """남은 미체결 주문을 모두 체결한다 (보유 수량 반영)."""
        with self.lock:
            for o in self.open_orders:
                self.pos[o["stock_code"]] += o["unfilled_qty"] if o["side"] == "BUY" else -o["unfilled_qty"]
            self.open_orders.clear()
            self.open_fill_at = None

    # -- 주문 --------------------------------------------------------------
    def execute_order(self, executor: OrderExecutor, signal: Signal, ord_dvsn: str, ord_unpr: str,
                      ord_qty: int) -> pd.DataFrame:
        with self.lock:
            side = "BUY" if signal.action == Action.BUY else "SELL"
            self.orders.append((signal.stock_code, side, ord_qty, signal.reason, ord_dvsn))
            modes = self.order_modes.get((signal.stock_code, side))
            mode = modes.pop(0) if modes else "ok"
            if mode in ("ok", "timeout_filled"):
                self.pos[signal.stock_code] += ord_qty if side == "BUY" else -ord_qty
                px = self.last_px.get(signal.stock_code, 0)
                self.fills.append({"date": "2026-10-16", "time": f"10:{len(self.orders):02d}:00",
                                   "order_no": str(len(self.orders)), "side": side, "code": signal.stock_code,
                                   "name": NAMES.get(signal.stock_code, signal.stock_code), "qty": ord_qty,
                                   "price": float(px), "amount": ord_qty * px})
            elif mode == "timeout_open":
                self.open_orders.append({"order_no": str(len(self.orders)), "stock_code": signal.stock_code,
                                         "side": side, "unfilled_qty": ord_qty})
            no = str(len(self.orders))
            n_fail = self.fail_holdings_after_side.get((signal.stock_code, side), self.fail_holdings_after_order)
            if n_fail:
                self.fail_holdings = n_fail
        if mode == "ok":
            executor.position_manager.refresh()  # 실제 _execute_order 처럼 성공 후 캐시 무효화
            return pd.DataFrame([{"ODNO": no}])
        failed = pd.DataFrame()
        uncertain = mode.startswith("timeout")
        failed.attrs.update(error_code="0" if uncertain else "TEST", error_msg="Read timed out" if uncertain else "거부",
                            uncertain=uncertain)
        return failed


@pytest.fixture
def session(monkeypatch, tmp_path):
    """run_session 을 돌릴 가짜 환경. 반환: make_broker (make.log = main 로그 메시지, make.failed = 대기 사유)"""
    log: List[str] = []
    failed_reasons: List[str] = []
    state: Dict[str, Any] = {}
    warmups: List[str] = []

    def make(scripts: Dict[str, List[Optional[int]]], deposit=None, watchlist=None, pairs=None,
             pos: Optional[Dict[str, int]] = None) -> FakeBroker:
        b = FakeBroker(scripts, deposit, pos)
        state["broker"] = b
        monkeypatch.setattr(main, "WATCHLIST", watchlist or {c: NAMES[c] for c in scripts})
        monkeypatch.setattr(main, "PAIRS", pairs if pairs is not None else {})
        monkeypatch.setattr(main, "is_market_open", b.is_market_open)
        monkeypatch.setattr(data_fetcher, "get_orderbook", b.get_orderbook)
        monkeypatch.setattr(data_fetcher, "get_deposit", b.get_deposit)
        monkeypatch.setattr(data_fetcher, "get_holdings", lambda env="demo", fresh=False: b.holdings(env, fresh)
                            if b.fail_holdings == 0 else pd.DataFrame())  # 캐시 조회: 실패는 빈 DataFrame
        monkeypatch.setattr(data_fetcher, "get_holdings_checked", b.holdings)
        monkeypatch.setattr(data_fetcher, "get_pending_orders", b.pending_orders)
        monkeypatch.setattr(data_fetcher, "get_daily_fills", b.daily_fills)
        monkeypatch.setattr(OrderExecutor, "_execute_order",
                            lambda self, signal, ord_dvsn, ord_unpr, ord_qty:
                            b.execute_order(self, signal, ord_dvsn, ord_unpr, ord_qty))
        monkeypatch.setattr(main.time, "time", lambda: b.clock)
        return b

    orig_failed = ScalpEngine.order_failed

    def recording_failed(self, ts, retry_after_sec=5.0, reason="주문 실패 후 대기"):
        failed_reasons.append(reason)
        return orig_failed(self, ts, retry_after_sec, reason)

    orig_warm = main.warm_up_scalper

    def warm(client):
        warmups.append(client.stock_code)
        orig_warm(client)  # get_intraday_minutes 가 빈 목록 → '워밍업 생략' 경로

    async def fast_sleep(stop_event, seconds):
        await asyncio.sleep(0.003)
        return stop_event.is_set()

    monkeypatch.setattr(ScalpEngine, "order_failed", recording_failed)
    monkeypatch.setattr(main, "warm_up_scalper", warm)
    monkeypatch.setattr(main, "_sleep_or_stop", fast_sleep)
    # 멈춤 감시도 짧게 (PC 대기 감지 테스트). Windows 시계 해상도(약 16ms)보다 짧으면 잠들지 않고 돌아 루프를 잡아먹는다
    monkeypatch.setattr(session_watch, "HEARTBEAT_SEC", 0.02)
    monkeypatch.setattr(main, "ENV_DV", "demo")
    monkeypatch.setattr(main, "STRATEGY", "scalp")
    monkeypatch.setattr(main, "SCALP_PARAMS", PARAMS)
    monkeypatch.setattr(main, "RECORD_TICKS", True)
    monkeypatch.setattr(main, "MAX_ORDER_AMOUNT", 0)
    monkeypatch.setattr(main, "MAX_POSITION_PCT", 100.0)
    monkeypatch.setattr(main, "KILL_SWITCH_CHECK_INTERVAL_SEC", 0)
    monkeypatch.setattr(main, "POLL_INTERVAL_SEC", 0.002)
    monkeypatch.setattr(main, "REVIEW_LOG_PATH", str(tmp_path / "reviews.jsonl"))
    monkeypatch.setattr(main, "_active_clients", {})
    monkeypatch.setattr(main, "_main_loop", None)
    monkeypatch.setattr(main, "_tick_writer", None)
    monkeypatch.setenv("TRADE_REVIEWER", "off")
    monkeypatch.setattr(data_fetcher, "get_buyable_amount", lambda c, p, e: {"quantity": 10_000})
    monkeypatch.setattr(data_fetcher, "get_intraday_minutes", lambda c, e, **kw: [])
    monkeypatch.setattr(data_fetcher, "get_daily_prices", lambda c, days, env_dv: pd.DataFrame())
    monkeypatch.setattr(websocket_manager, "_ws_manager", websocket_manager.OrderbookWebSocketManager(poll_interval=0.002))
    main.KILL_SWITCH_EVENT.clear()
    BOT_STATE.reset()
    make.log, make.failed, make.warmups = log, failed_reasons, warmups

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            log.append(record.getMessage())

    handler, main_logger = Collect(logging.INFO), logging.getLogger("main")
    old_level = main_logger.level
    main_logger.addHandler(handler)
    main_logger.setLevel(logging.INFO)
    yield make
    main_logger.removeHandler(handler)
    main_logger.setLevel(old_level)
    main.KILL_SWITCH_EVENT.clear()
    BOT_STATE.reset()


async def _run_session(stop: Optional[asyncio.Event] = None) -> str:
    main._main_loop = asyncio.get_running_loop()  # request_shutdown 이 이 루프로 넘기게 (monkeypatch 가 복원)
    return await asyncio.wait_for(main.run_session(stop or asyncio.Event()), timeout=10)


def _events() -> List[Dict[str, Any]]:
    return BOT_STATE.snapshot()["events"][::-1]  # 오래된 순


def _tick_rows(tmp_path) -> List[dict]:
    f = tmp_path / "logs" / f"ticks-{date.today().isoformat()}.jsonl"
    assert f.exists(), "틱 파일이 임시 LOG_DIR 에 기록돼야 한다"
    return [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# 정상 세션: 돌파 매수 → 익절, 짝 종목 차단, 장 마감
# ---------------------------------------------------------------------------

def test_full_session_breakout_buy_take_profit_pair_block_and_market_close(session, tmp_path):
    broker = session({"069500": LONG, "114800": INVERSE},
                     pairs={"069500": "114800", "114800": "069500"})

    reason = asyncio.run(_run_session())

    assert reason == "market_closed"
    # 주문: 정방향만 매수 1회 → 익절 매도 1회 (시장가, 엔진 수량 9주)
    assert [(c, s, q) for c, s, q, _, _ in broker.orders] == [("069500", "BUY", 9), ("069500", "SELL", 9)]
    assert "모멘텀 돌파" in broker.orders[0][3] and "익절" in broker.orders[1][3]
    assert all(o[4] == "01" for o in broker.orders)  # 시장가
    assert broker.pos == {"069500": 0, "114800": 0}
    # 짝 종목 차단: 인버스 돌파는 반대 종목 보유 중이라 막혔다
    assert any(r.startswith("반대 종목(KODEX 200) 보유 중") for r in session.failed)
    assert not any(o[0] == "114800" for o in broker.orders)
    # 이벤트
    msgs = [e["message"] for e in _events()]
    assert msgs[0] == "세션 시작 (모의)"
    assert any(m.startswith("초단타 매수 KODEX 200 9주 @ 110,100원") for m in msgs)
    assert any(m.startswith("초단타 매도 KODEX 200 9주 @ 110,500원 +") for m in msgs)
    assert msgs[-1] == "세션 종료 (market_closed)"
    sell = next(e for e in _events() if e.get("side") == "SELL")
    assert sell["ok"] is True and sell["pnl"] > 0
    # 대시보드 상태
    snap = BOT_STATE.snapshot()
    assert snap["status"] == "stopping" and snap["env_dv"] == "demo" and snap["reviewer"] == "off"
    row = next(s for s in snap["stocks"] if s["code"] == "069500")
    assert row["trades_today"] == 1 and row["pnl_today"] > 0 and row["position"] is None
    assert snap["kill_switch"]["baseline"] == 10_000_000 and snap["kill_switch"].get("triggered") is not True
    # 로그: 시작·종료(장 마감), 남은 포지션 경고 없음
    assert "자동매매 봇 시작 (모의)" in session.log
    assert "세션 종료: market_closed" in session.log
    assert not any("포지션이 남은" in m for m in session.log)
    # 틱 파일은 임시 LOG_DIR 에 (실제 logs/ 아님), 두 종목의 모든 틱
    assert resolve_log_dir() == tmp_path / "logs"
    rows = _tick_rows(tmp_path)
    assert {r["code"] for r in rows} == {"069500", "114800"}
    assert len(rows) == broker.served["069500"] + broker.served["114800"] == len(LONG) + len(INVERSE)
    assert rows[0]["bid1"] is not None and rows[0]["ask_vol"] == 100
    # 섀도(가상) 매매: 같은 틱으로 현재 설정·프리셋 가상 청산이 임시 LOG_DIR 에 기록되고, 실제 매도 이벤트는 MFE/MAE 포함
    shadow = [json.loads(line) for line in
              (tmp_path / "logs" / f"shadow-{date.today().isoformat()}.jsonl").read_text(encoding="utf-8").splitlines()]
    assert "current" in {r["variant"] for r in shadow} and all(r["code"] in ("069500", "114800") for r in shadow)
    assert {"mfe_pct", "mae_pct", "pnl", "reason"} <= set(shadow[0])
    assert sell["mfe_pct"] >= sell["net_pct"] and "mae_pct" in sell
    # 장 마감 세션은 일일 보고서를 임시 폴더에 남긴다 (가상 비교 절 포함)
    report = tmp_path / "logs" / "reports" / f"report-{date.today().isoformat()}.md"
    assert "## 프리셋 가상 비교" in report.read_text(encoding="utf-8")
    # 세션 정리
    assert main._active_clients == {} and main._tick_writer is None and main.get_active_kill_switch() is None
    assert sorted(session.warmups) == ["069500", "114800"]


# ---------------------------------------------------------------------------
# 킬 스위치: 세션 중 자산 급감 → 전량 매도, 이후 매수 없음
# ---------------------------------------------------------------------------

def test_kill_switch_mid_session_liquidates_and_blocks_further_buys(session, tmp_path):
    def deposit(b: FakeBroker) -> int:
        bought = any(o[1] == "BUY" for o in b.orders)
        return 9_500_000 if bought else 10_000_000  # 매수 뒤 -5% → 발동

    # 짝 없음: 인버스 돌파가 막히는 이유는 오직 킬 스위치여야 한다
    broker = session({"069500": LONG, "114800": INVERSE}, deposit=deposit, pairs={})

    reason = asyncio.run(_run_session())

    assert reason == "kill_switch"
    sides = [(c, s, q) for c, s, q, _, _ in broker.orders]
    assert sides[0] == ("069500", "BUY", 9)
    assert sides[1] == ("069500", "SELL", 9) and "킬 스위치 전량매도" in broker.orders[1][3]
    assert len(sides) == 2  # 발동 뒤 추가 매수(인버스 돌파 포함)·매도 없음
    assert broker.pos["069500"] == 0
    assert broker.scripts["069500"] or broker.scripts["114800"], "킬 스위치로 장 마감 전에 끝나야 한다"
    assert main.KILL_SWITCH_EVENT.is_set()
    snap = BOT_STATE.snapshot()
    assert snap["kill_switch"]["triggered"] is True and snap["kill_switch"]["loss_rate"] <= -0.03
    kinds = [e["kind"] for e in _events()]
    assert "kill_switch" in kinds and _events()[-1]["message"] == "세션 종료 (kill_switch)"
    assert any(m.startswith("킬 스위치 전량 매도 시작") for m in session.log)
    assert "전량매도 접수: KODEX 200(069500) 9주" in session.log
    assert any(m.startswith("킬 스위치로 인해 프로그램 종료 신호 전송") for m in session.log)
    assert "세션 종료: kill_switch" in session.log
    assert not any("포지션이 남은" in m for m in session.log)  # 이미 전량 매도했으므로
    assert (tmp_path / "logs" / "reports").is_dir()  # 킬 스위치 세션도 보고서


# ---------------------------------------------------------------------------
# 정지 요청: 포지션을 남긴 채 멈추면 경고, 보고서 없음
# ---------------------------------------------------------------------------

def test_session_keeps_research_data_and_compresses_old_ticks(session, tmp_path, monkeypatch):
    """운영 로그 보관 기간(LOG_RETENTION_DAYS)이 짧아도 틱·섀도 기록은 지우지 않고, 오래된 틱은 세션 시작 때 압축한다"""
    monkeypatch.setenv("LOG_RETENTION_DAYS", "1")
    logs = tmp_path / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    # 세션 픽스처가 main.time.time 을 T0 로 바꾸면 date.today() 도 T0 날짜가 된다(CPython 은 time.time 을 읽음) -
    # 실제 오늘 기준으로 잡으면 날짜가 지나며 압축 기준(T0 − TICK_COMPRESS_DAYS)보다 늦어져 깨진다
    old_day = (datetime.fromtimestamp(T0).date() - timedelta(days=60)).isoformat()
    (logs / f"ticks-{old_day}.jsonl").write_text('{"code": "069500", "price": 1}\n', encoding="utf-8")
    (logs / f"shadow-{old_day}.jsonl").write_text('{"variant": "current"}\n', encoding="utf-8")
    session({"069500": LONG})

    assert asyncio.run(_run_session()) == "market_closed"

    assert not (logs / f"ticks-{old_day}.jsonl").exists()
    with gzip.open(logs / f"ticks-{old_day}.jsonl.gz", "rt", encoding="utf-8") as f:
        assert f.read() == '{"code": "069500", "price": 1}\n'
    assert (logs / f"shadow-{old_day}.jsonl").read_text(encoding="utf-8") == '{"variant": "current"}\n'
    assert (logs / f"ticks-{date.today().isoformat()}.jsonl").exists()  # 오늘 틱은 그대로


def test_shadow_cleanup_error_does_not_break_session_end(session, tmp_path, monkeypatch):
    """세션 정리 중 가상 포지션 정리가 실패해도 기록기 닫기·보고서 등 나머지 정리는 이어진다"""
    session({"069500": LONG})

    def boom(self):
        raise RuntimeError("shadow cleanup bug")

    monkeypatch.setattr(main.SignalClient, "close_shadow", boom)
    assert asyncio.run(_run_session()) == "market_closed"
    assert any(m.startswith("섀도 매매 정리 예외 (069500)") for m in session.log)
    assert main._shadow_writer is None and main._tick_writer is None
    assert (tmp_path / "logs" / "reports" / f"report-{date.today().isoformat()}.md").exists()


def test_stop_request_with_open_position_warns_and_skips_report(session, tmp_path):
    broker = session({"069500": LONG})

    async def run():
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        broker.on_tick = lambda code, idx: loop.call_soon_threadsafe(stop.set) if idx == 35 else None
        return await _run_session(stop)

    reason = asyncio.run(run())

    assert reason == "stopped"
    assert [(c, s) for c, s, *_ in broker.orders] == [("069500", "BUY")]
    assert any(m.startswith("초단타 포지션이 남은 채 세션 종료: KODEX 200 9주") for m in session.log)
    assert "세션 종료: stopped" in session.log
    assert not (tmp_path / "logs" / "reports").exists()


# ---------------------------------------------------------------------------
# 스윙 전략·틱 기록 끔
# ---------------------------------------------------------------------------

def test_swing_session_without_tick_recording(session, tmp_path, monkeypatch):
    broker = session({"069500": [110_000] * 5})
    monkeypatch.setattr(main, "STRATEGY", "swing_rsi")
    monkeypatch.setattr(main, "RECORD_TICKS", False)

    assert asyncio.run(_run_session()) == "market_closed"
    assert broker.orders == [] and session.warmups == []  # 스윙은 엔진·워밍업 없음
    assert not list(tmp_path.rglob("ticks-*.jsonl"))
    assert BOT_STATE.snapshot()["stocks"][0]["price"] == 110_000


# ---------------------------------------------------------------------------
# 서비스 모드: 장 마감 뒤 다음 거래일 대기 중 정지
# ---------------------------------------------------------------------------

def test_run_bot_daily_waits_after_close_and_stops_on_request(session):
    broker = session({"069500": LONG[:30]})

    async def run():
        stop = asyncio.Event()
        task = asyncio.create_task(main.run_bot(stop, daily=True))
        for _ in range(2000):
            await asyncio.sleep(0.005)
            snap = BOT_STATE.snapshot()
            if snap["status"] == "waiting_market" and snap["status_msg"].startswith("장 마감"):
                break
        else:
            raise AssertionError("장 마감 대기 상태가 되지 않음")
        stop.set()
        return await asyncio.wait_for(task, 5)

    assert asyncio.run(run()) == "stopped"
    assert BOT_STATE.status == "stopped"
    assert "세션 종료: market_closed" in session.log
    assert broker.served["069500"] == 30
