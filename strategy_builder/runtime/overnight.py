"""
오버나잇 다리 - 낮에는 초단타, 밤에는 남은 돈 전체로 ETF 를 들고 간다 (설계: docs/superpowers/specs/2026-10-30-overnight-design.md)

초단타 세션(`strategy=scalp`) 안에서 돈다. 세션을 시작하면 지난밤 산 ETF 를 팔고, 15:12(`BUY_TIME`)~15:18 에 그때의
매수가능금액(예산 안)으로 설정 종목을 사서 밤을 넘긴다. 주문은 자산배분과 같은 라운드(`alloc_runner.RoundTrader` - 상대
호가 지정가·30초·취소·재주문)이고, 매수도 1회 주문 상한 이하 여러 주문으로 나눠 그날 다 산다.

- 오버나잇 종목은 초단타 관심종목과 겹치지 않는다(잔고 전후 비교로 체결을 확인하는 방식이 섞인다 - 설정 검사).
- 오버나잇 종목의 계좌 수량 전체를 자기 보유로 본다(이 계좌에서 그 종목을 손으로 들지 않는다).
- 밤마다 추정 손익(수수료 양쪽, 과세 ETF 는 이익의 15.4%)을 상태 파일에 쌓고, 고점 대비 낙폭이 예산의 한도 % 이상이면
  매수를 멈춘다(대시보드 '재개').
- **120일선 필터**(2026-11-13 사용자 결정): 종목마다 15:12 현재가가 120일 이동평균(어제까지 종가 119개 + 현재가) 위일
  때만 그날 밤 들고 간다. 아래면 그 종목 몫은 비워 둔다(현금). 일봉 조회 실패는 1분 뒤 다시(15:18 넘으면 그날 안 삼).
- 상태 파일: OVERNIGHT_STATE_PATH(테스트·이전용) 또는 config/overnight_state.<demo|real>.json, 원자 저장. 깨진 파일은
  덮어쓰지 않는다(`broken` - 그날 매수 안 함, 아침 매도는 함).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import threading
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from strategy_builder.envutil import env_str

from .alloc_runner import (
    BUYABLE_FAIL_NOTE,
    EXEC_DEADLINE,
    SPREAD_MAX_PCT,
    STALE_DAYS,
    Account,
    AllocBroker,
    RoundTrader,
)
from .logfiles import DailyJsonlWriter
from .overnight_names import OVERNIGHT_NAMES  # 이름표는 따로 - 보고서 절이 이 모듈(→ kis_auth)을 import 하지 않게
from .profile import PROJECT_ROOT, current
from .state import BOT_STATE

logger = logging.getLogger(__name__)

BUY_TIME = "15:12"  # 매수 시작 (초단타 신규 진입 마감 15:10 뒤, 15:18 EXEC_DEADLINE 까지 재주문)
SELL_DEADLINE = "09:30"  # 이 시각까지 다 못 팔면 오류 이벤트 한 번 (그 뒤도 SELL_RETRY_SEC 마다 다시)
SELL_RETRY_SEC = 300  # 아침 매도를 다 못 했을 때 다시 시도하는 간격
ACCOUNT_RETRY_SEC = 60  # 계좌·호가·일봉·매수가능 조회 실패 뒤 다시 시도하는 간격
NIGHT_LOSS_ALERT_PCT = 2.0  # 한 밤 손실이 판 몫 원가의 이 % 이상이면 외부 알림
TAX_RATE = 0.154  # 해외지수·금 ETF 매매차익 배당소득세 (이익 난 매도마다, 손실과 상계 없음)
TAXED_CODES = frozenset({"143850", "133690", "360750"})  # 평가 후보 중 과세 ETF (research-log §2-21)
TREND_MA_DAYS = 120  # 120일선 필터 - 현재가 > (어제까지 종가 119개 + 현재가) 평균일 때만 산다
TREND_LOOKBACK_DAYS = 250  # 일봉 조회 범위(달력일) - 약 170거래일 (KIS 2~3쪽)


@dataclass(frozen=True)
class OvernightLimits:
    """오버나잇 한도·종목 (설정 `overnight_*` + 1회 주문 상한·수수료).

    Attributes:
        codes: 오버나잇 종목 (균등 비중).
        budget: 예산(원) - 실제로 쓰는 돈은 min(예산, 매수가능금액 + 못 판 보유 평가액).
        max_order_amount: 1회 주문 상한(원, 0 = 제한 없음 - 모의).
        max_drawdown_pct: 누적 손익의 고점 대비 낙폭 한도(예산 대비 %).
        dry_run: True 면 주문 없이 계획만 기록.
        commission_pct: 편도 수수료(%) - 손익 추정용.
    """

    codes: Tuple[str, ...] = ()
    budget: int = 1_000_000
    max_order_amount: int = 0
    max_drawdown_pct: float = 15.0
    dry_run: bool = True
    commission_pct: float = 0.015


def buy_targets(codes: Sequence[str], asks: Mapping[str, int], held_value: Mapping[str, float], cash: float,
                budget: float) -> Dict[str, int]:
    """오늘 살 주식 수 (스펙 §4-2) - 예산을 넘지 않게 내림.

    전체 예산 B = min(budget, cash + 오버나잇 종목 보유 평가액). 종목마다 (B / 종목 수 − 그 종목 보유 평가액) 을 매도1 로
    나눠 내림, 0 이하면 0. 호가가 없는 종목은 0 (그 몫은 쓰지 않는다).

    Args:
        codes: 오버나잇 종목.
        asks: 종목 → 매도1.
        held_value: 종목 → 아침에 못 판 보유 평가액.
        cash: 매수가능금액.
        budget: 설정 예산.

    Returns:
        종목 → 살 주식 수.
    """
    if not codes:
        return {}
    total = min(float(budget), float(cash) + sum(float(held_value.get(c, 0)) for c in codes))
    each = total / len(codes)
    out: Dict[str, int] = {}
    for c in codes:
        ask = asks.get(c)
        out[c] = max(0, math.floor((each - float(held_value.get(c, 0))) / ask)) if ask else 0
    return out


def trend_above(prev_closes: Sequence[float], price: float, days: int = TREND_MA_DAYS) -> Optional[Tuple[bool, float]]:
    """120일선 판단 - 오늘 가격이 (어제까지 종가 days−1 개 + 오늘 가격) 평균보다 높은가.

    연구 정의(research_overnight.ma_filtered: 그날 종가 > 그날까지 120개 평균)에서 종가 대신 15:12 현재가를 쓴다.
    '현재가 > (119개 + 현재가) / 120' 은 '현재가 > 119개 평균'과 같다. 같으면 아래로 본다.

    Args:
        prev_closes: 어제까지 일봉 종가 (오래된 것부터).
        price: 오늘 현재가.
        days: 이동평균 일수.

    Returns:
        (위인가, 이동평균), 종가가 days−1 개보다 적거나 가격이 0 이하면 None (판단 못 함).
    """
    if price <= 0 or len(prev_closes) < days - 1:
        return None
    window = [float(v) for v in list(prev_closes)[-(days - 1):]]
    ma = (sum(window) + price) / days
    return price > ma, ma


def night_pnl(cost: float, proceeds: float, commission_pct: float, taxed: bool) -> float:
    """한 밤 추정 손익 = 매도 대금 − 원가 − 양쪽 수수료 − (과세 ETF 면 이익의 15.4%).

    Args:
        cost: 판 수량의 원가(원).
        proceeds: 매도 대금(원).
        commission_pct: 편도 수수료(%).
        taxed: 과세 ETF 여부.

    Returns:
        손익(원).
    """
    pnl = proceeds - cost - (cost + proceeds) * commission_pct / 100
    return pnl - TAX_RATE * max(proceeds - cost, 0.0) if taxed else pnl


def default_state_path() -> Path:
    """상태 파일 경로 (OVERNIGHT_STATE_PATH > config/overnight_state.<현재 프로필>.json, 상대 경로는 프로젝트 기준)."""
    raw = env_str("OVERNIGHT_STATE_PATH")
    if raw:
        p = Path(raw)
        return p if p.is_absolute() else PROJECT_ROOT / p
    return PROJECT_ROOT / "config" / f"overnight_state.{current()}.json"


def _is_num(v: Any) -> bool:
    """bool 이 아닌 유한한 숫자인지."""
    return not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)


class OvernightState:
    """오버나잇 상태 (계좌 하나 = 파일 하나). 바꾸는 메서드는 바로 저장한다(깨진 파일이면 저장하지 않음).

    Attributes:
        qty: 오버나잇이 산 것으로 기록한 수량 {코드: 주}.
        cost: 그 보유분의 총원가 {코드: 원}.
        cum_pnl: 밤마다 확정한 추정 손익의 누적(원).
        peak_pnl: 누적의 고점(원, 0 에서 시작 - '재개' 때 그때 누적으로).
        halted: 낙폭 한도로 매수를 멈췄는지 ('재개' 까지).
        halted_at: 멈춘 시각 (ISO).
        halt_reason: 멈춘 사유.
        last_buy_day: 마지막으로 매수를 마친 날짜 YYYY-MM-DD (같은 날 다시 사지 않게).
        broken: 파일을 읽지 못했는지 (True 면 저장하지 않고, 실행기는 그날 사지 않는다).
    """

    def __init__(self, path: Optional[Path] = None) -> None:
        """빈 상태 (파일은 load 로 읽는다).

        Args:
            path: 상태 파일 (None 이면 `default_state_path`).
        """
        self.path = Path(path) if path else default_state_path()
        self._lock = threading.Lock()
        self.qty: Dict[str, int] = {}
        self.cost: Dict[str, float] = {}
        self.cum_pnl = 0.0
        self.peak_pnl = 0.0
        self.halted = False
        self.halted_at: Optional[str] = None
        self.halt_reason = ""
        self.last_buy_day: Optional[str] = None
        self.broken = False

    def load(self) -> "OvernightState":
        """파일을 읽는다. 없으면 빈 상태, 못 읽거나 형식이 틀리면 `broken` + 오류 로그 (예외 없음).

        Returns:
            self (``OvernightState().load()`` 로 쓰게).
        """
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, NotADirectoryError):  # 부모가 파일이면 POSIX 는 NotADirectoryError - 역시 '파일 없음'
            return self
        except (OSError, ValueError) as e:
            return self._mark_broken(f"읽기 실패: {e}")
        qty, cost = (data.get("qty", {}), data.get("cost", {})) if isinstance(data, dict) else (None, None)
        ok = (isinstance(data, dict) and isinstance(qty, dict) and isinstance(cost, dict)
              and all(isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v >= 0
                      for k, v in qty.items())
              and all(isinstance(k, str) and _is_num(v) for k, v in cost.items())
              and all(_is_num(data.get(k, 0.0)) for k in ("cum_pnl", "peak_pnl"))
              and isinstance(data.get("halted", False), bool)
              and all(data.get(k) is None or isinstance(data.get(k), str)
                      for k in ("halted_at", "halt_reason", "last_buy_day")))
        if not ok:
            return self._mark_broken("형식이 틀림")
        self.qty = {k: v for k, v in qty.items() if v > 0}
        self.cost = {k: float(v) for k, v in cost.items() if k in self.qty}
        self.cum_pnl = float(data.get("cum_pnl", 0.0))
        self.peak_pnl = float(data.get("peak_pnl", 0.0))
        self.halted = data.get("halted", False)
        self.halted_at = data.get("halted_at")
        self.halt_reason = data.get("halt_reason") or ""
        self.last_buy_day = data.get("last_buy_day")
        return self

    def _mark_broken(self, why: str) -> "OvernightState":
        """깨진 파일로 표시하고 오류 로그를 남긴다 (파일은 그대로 둔다)."""
        self.broken = True
        logger.error("오버나잇 상태 파일이 깨져 덮어쓰지 않습니다 (%s): %s - 고치거나 지우기 전에는 매수하지 않습니다",
                     self.path, why)
        return self

    def to_dict(self) -> Dict[str, Any]:
        """화면·저장용 사본."""
        return {"qty": dict(self.qty), "cost": dict(self.cost), "cum_pnl": self.cum_pnl, "peak_pnl": self.peak_pnl,
                "halted": self.halted, "halted_at": self.halted_at, "halt_reason": self.halt_reason,
                "last_buy_day": self.last_buy_day, "broken": self.broken}

    # -- 읽기 -----------------------------------------------------------------

    def codes(self) -> List[str]:
        """기록 수량이 있는 종목 (정렬)."""
        return sorted(c for c, q in self.qty.items() if q > 0)

    def drawdown_pct(self, budget: float) -> float:
        """누적 손익의 고점 대비 낙폭(예산 대비 %, 양수). 예산이 0 이하면 0."""
        if budget <= 0:
            return 0.0
        return max(0.0, (self.peak_pnl - self.cum_pnl) / budget * 100)

    # -- 쓰기 (바뀔 때마다 저장) ------------------------------------------------

    def record_buy(self, code: str, qty: int, amount: float) -> None:
        """산 수량과 금액을 더한다.

        Args:
            code: 종목.
            qty: 체결 수량.
            amount: 체결 금액(원).
        """
        with self._lock:
            self.qty[code] = self.qty.get(code, 0) + int(qty)
            self.cost[code] = self.cost.get(code, 0.0) + float(amount)
            self._save_locked()

    def _sold_cost_locked(self, code: str, qty: int, proceeds: float, fallback_avg: Optional[float]) -> Tuple[float, int, float]:
        """판 몫의 원가 (잠금은 호출부) → (원가, 기록 안 수량, 기록 평균원가)."""
        held = self.qty.get(code, 0)
        known = min(held, int(qty))
        avg = self.cost.get(code, 0.0) / held if held else 0.0
        unit = fallback_avg if fallback_avg else (proceeds / qty if qty else 0.0)
        return avg * known + unit * (int(qty) - known), known, avg

    def sold_cost(self, code: str, qty: int, proceeds: float, fallback_avg: Optional[float] = None) -> float:
        """`record_sell` 이 쓸 판 몫의 원가 (기록은 바꾸지 않음 - 손실 알림 기준).

        Args:
            code: 종목.
            qty: 판 수량.
            proceeds: 매도 대금(원).
            fallback_avg: 기록 밖 수량의 주당 원가.

        Returns:
            원가(원).
        """
        with self._lock:
            return self._sold_cost_locked(code, qty, proceeds, fallback_avg)[0]

    def record_sell(self, code: str, qty: int, proceeds: float, *, commission_pct: float, taxed: bool,
                    fallback_avg: Optional[float] = None) -> float:
        """판 몫의 손익을 확정해 누적·고점에 더한다.

        기록 수량만큼은 기록 평균원가, 기록보다 많이 판 몫(결과 불명 체결·손으로 산 같은 종목)은 `fallback_avg`
        (계좌 평균단가, 없으면 매도 단가 - 손익 0 에 수수료만)를 원가로 본다.

        Args:
            code: 종목.
            qty: 판 수량.
            proceeds: 매도 대금(원).
            commission_pct: 편도 수수료(%).
            taxed: 과세 ETF 여부.
            fallback_avg: 기록 밖 수량의 주당 원가.

        Returns:
            이번 손익(원).
        """
        with self._lock:
            held = self.qty.get(code, 0)
            cost, known, avg = self._sold_cost_locked(code, qty, proceeds, fallback_avg)
            pnl = night_pnl(cost, proceeds, commission_pct, taxed)
            left = held - known
            if left > 0:
                self.qty[code] = left
                self.cost[code] = self.cost.get(code, 0.0) - avg * known
            else:
                self.qty.pop(code, None)
                self.cost.pop(code, None)
            self.cum_pnl += pnl
            self.peak_pnl = max(self.peak_pnl, self.cum_pnl)
            self._save_locked()
            return pnl

    def forget(self, code: str) -> None:
        """기록만 지운다 (계좌에 없는 기록 - 킬 스위치·손으로 판 경우, 손익은 모름)."""
        with self._lock:
            self.qty.pop(code, None)
            self.cost.pop(code, None)
            self._save_locked()

    def mark_bought(self, day: str) -> None:
        """그날 매수를 마쳤다고 기록한다 (같은 날 재시작해도 다시 사지 않게)."""
        with self._lock:
            self.last_buy_day = day
            self._save_locked()

    def halt(self, reason: str, now: str) -> None:
        """낙폭 한도로 매수 중지 ('재개' 까지 유지)."""
        with self._lock:
            self.halted, self.halted_at, self.halt_reason = True, now, reason
            self._save_locked()

    def resume(self) -> float:
        """정지를 풀고 지금 누적을 새 고점으로 잡는다 (대시보드 '재개').

        Returns:
            새 고점(원).

        Raises:
            OSError: 상태 파일을 저장하지 못함 (메모리 값은 바뀌었지만 다음 세션은 정지로 읽는다 - 성공으로 알리면 안 된다).
        """
        with self._lock:
            self.halted, self.halted_at, self.halt_reason = False, None, ""
            self.peak_pnl = self.cum_pnl
            if not self._save_locked():
                raise OSError(f"오버나잇 상태 파일 저장 실패: {self.path}")
            return self.peak_pnl

    def _save_locked(self) -> bool:
        """통째로 원자 저장 (잠금은 호출부가 쥔다). 깨진 파일이면 저장하지 않는다. 실패는 로그만 - 저장했으면 True."""
        if self.broken:
            return False
        data = {"saved_at": datetime.now().isoformat(timespec="seconds"), **self.to_dict()}
        data.pop("broken")
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as e:
            logger.error("오버나잇 상태 파일 저장 실패 (%s): %s - 재시작하면 이 변경을 모릅니다", self.path, e)
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            return False
        return True


def _at(day: datetime, hhmm: str) -> datetime:
    """그날의 HH:MM 시각."""
    return datetime.combine(day.date(), time.fromisoformat(hhmm))


class OvernightRunner(RoundTrader):
    """오버나잇 아침 매도·15:12 매수 (블로킹 - 세션은 asyncio.to_thread 로 부른다).

    주문 라운드는 자산배분과 같고(`RoundTrader`), 매수도 1회 주문 상한 이하 여러 주문으로 나눠 그날 다 산다(`split_buys`).
    정지(`stop`)하면 라운드 사이 대기를 바로 깨고, 그 라운드의 우리 미체결을 취소한 뒤 끝낸다. 매수는 정지 요청 뒤
    새 주문을 내지 않는다.

    Attributes:
        limits: 한도·종목 (세션이 설정 변경을 반영해 바꿔 넣는다 - 종목은 세션 시작 값 그대로).
        state: 상태 파일.
        enabled: 오늘 매수를 해도 되는가 (세션 중 설정에서 끄면 False - 아침 매도는 계속).
        last_sell: 마지막 아침 매도 결과 (화면용).
        last_buy: 마지막 매수 결과 (화면용).
    """

    split_buys = True

    def __init__(self, broker: AllocBroker, limits: OvernightLimits, state: OvernightState, *,
                 writer: Optional[DailyJsonlWriter] = None, now: Callable[[], datetime] = datetime.now,
                 names: Optional[Dict[str, str]] = None) -> None:
        """
        Args:
            broker: 계좌·시세·주문 (`KisAllocBroker(…, reason="오버나잇")` 또는 가짜).
            limits: 한도·종목.
            state: 상태 파일 (load 한 것).
            writer: logs/<env>/overnight-날짜.jsonl 기록기 (None 이면 기록 안 함).
            now: 현재 시각 (테스트 시계).
            names: 종목명 덮어쓰기 (기본 `OVERNIGHT_NAMES`, 모르는 종목은 일봉 조회의 종목명으로 채운다).
        """
        self._stop_evt = threading.Event()
        super().__init__(broker, label="오버나잇", writer=writer, now=now, sleep=self._stop_evt.wait)
        self.limits = limits
        self.state = state
        self.enabled = True
        self.names = {**OVERNIGHT_NAMES, **(names or {})}
        self.last_sell: Dict[str, Any] = {}
        self.last_buy: Dict[str, Any] = {}
        self._halt_noted = False
        self._disabled_noted = False
        self._sell_fail_noted = False
        self._trend_fail_noted = False
        self._closes: Dict[str, Tuple[str, List[float]]] = {}  # 종목 → (날짜, 어제까지 종가) - 그날 한 번만 조회
        # 라운드 뒤 계좌 조회가 실패해 확인 못 한 아침 매도: 종목 → (그 라운드 전 수량, 주문 가격, 계좌 평균단가)
        self._unconfirmed: Dict[str, Tuple[int, int, Optional[float]]] = {}

    @property
    def order_cap(self) -> int:
        """1회 주문 상한 - 설정 `max_order_amount` (0 = 제한 없음, 모의)."""
        return self.limits.max_order_amount or 10 ** 12

    def stop(self) -> None:
        """정지 요청 - 대기 중이면 바로 깨고 다음 라운드·매수 주문을 내지 않는다."""
        self._stop_evt.set()

    def stop_requested(self) -> bool:
        """정지 요청이 있었는지."""
        return self._stop_evt.is_set()

    def _buyable(self, code: str, price: int) -> Optional[int]:
        """매수가능금액 - 실패는 None (브로커에 `buyable_checked` 가 있으면 그것, 없으면 `buyable`)."""
        checked = getattr(self.broker, "buyable_checked", None)
        return checked(code, price) if checked is not None else self.broker.buyable(code, price)

    def _desc(self, qty: Mapping[str, int]) -> str:
        """'TIGER 200 10주, …' 요약 (없으면 '없음')."""
        return ", ".join(f"{self._name(c)} {q}주" for c, q in qty.items() if q) or "없음"

    # -- 일봉 (120일선·종목명) -------------------------------------------------

    def _prev_closes(self, code: str) -> Optional[List[float]]:
        """어제까지 일봉 종가 (오래된 것부터, 그날 한 번만 조회). 조회 실패·빈 결과·7일 넘게 오래된 봉이면 None.

        종목명을 모르는 종목은 조회 결과의 종목명으로 채운다 (실행기가 이름으로 ETF 호가 단위를 고른다).
        """
        today = self.now().date()
        hit = self._closes.get(code)
        if hit is not None and hit[0] == today.isoformat():
            return hit[1]
        start = (today - timedelta(days=TREND_LOOKBACK_DAYS)).strftime("%Y%m%d")
        end = (today - timedelta(days=1)).strftime("%Y%m%d")
        got = self.broker.daily_closes(code, start, end)
        if got is None or got[1].empty:
            return None
        name, s = got
        if name:
            self.names.setdefault(code, name)
        s = s[s.index.date < today].sort_index()  # 오늘(진행 중) 봉은 쓰지 않는다
        if s.empty or (today - s.index[-1].date()).days > STALE_DAYS:
            return None
        vals = [float(v) for v in s.to_numpy()]
        self._closes[code] = (today.isoformat(), vals)
        return vals

    def _trend(self, code: str, price: int) -> Optional[Dict[str, Any]]:
        """120일선 판단 결과 {price, ma, above[, reason]} - 일봉을 못 받으면 None (다시 시도)."""
        closes = self._prev_closes(code)
        if closes is None:
            return None
        got = trend_above(closes, price)
        if got is None:
            return {"price": price, "ma": None, "above": False,
                    "reason": f"일봉 {len(closes)}개 < {TREND_MA_DAYS - 1}개 - 판단 못 함"}
        above, ma = got
        return {"price": price, "ma": round(ma, 2), "above": above}

    def _ensure_names(self, codes: Iterable[str]) -> None:
        """이름을 모르는 종목은 일봉 조회의 종목명으로 채운다 (실패하면 코드 그대로 - 아침 매도는 계속)."""
        for code in codes:
            if code not in self.names:
                self._prev_closes(code)

    # -- 아침 매도 -------------------------------------------------------------

    def _settle_unconfirmed(self, acct: Account) -> Tuple[Dict[str, int], float, float, float]:
        """앞선 시도에서 확인 못 한 매도 라운드를 지금 계좌로 정산한다 (그 라운드 전 수량 − 지금 수량 = 판 수량).

        Args:
            acct: 지금 계좌.

        Returns:
            (판 수량, 매도 대금, 원가, 손익) - 정산할 것이 없으면 빈 값.
        """
        sold: Dict[str, int] = {}
        proceeds = cost = pnl = 0.0
        for code, (before, price, avg) in sorted(self._unconfirmed.items()):
            n = before - acct.qty.get(code, 0)
            if n <= 0:
                continue
            amount = float(n * price)
            cost += self.state.sold_cost(code, n, amount, fallback_avg=avg)
            pnl += self.state.record_sell(code, n, amount, commission_pct=self.limits.commission_pct,
                                          taxed=code in TAXED_CODES, fallback_avg=avg)
            sold[code] = n
            proceeds += amount
        if self._unconfirmed:
            self._record("reconcile", unconfirmed={c: list(v) for c, v in self._unconfirmed.items()}, sold=sold)
        self._unconfirmed = {}
        return sold, proceeds, cost, pnl

    def sell_all(self) -> Dict[str, Any]:
        """아침 매도 - 설정 종목과 상태 파일에 기록된 종목의 계좌 보유를 모두 판다 (스펙 §1·§3).

        기록은 있는데 계좌에 없는 종목(킬 스위치·손으로 판 경우)은 기록만 지운다(손익 모름). 판 몫의 손익을 누적에 더한 뒤
        낙폭 한도를 점검한다. 라운드 뒤 계좌 조회가 실패하면 그 라운드를 기억해 두고 "retry" - 다음 시도에서 정산한다.

        Returns:
            status("retry" 계좌 조회 실패·체결 확인 못 함 | "none" 팔 것 없음 | "dry_run" | "done" | "partial"), side, day,
            held, sold, proceeds, cost, pnl, left, notes.
        """
        today = self._today()
        acct = self.broker.account()
        if acct is None:
            return {"status": "retry", "side": "SELL", "day": today}
        sold, proceeds_sum, cost_sum, pnl = self._settle_unconfirmed(acct)
        codes = sorted(set(self.limits.codes) | set(self.state.codes()))
        held = {c: acct.qty.get(c, 0) for c in codes if acct.qty.get(c, 0) > 0}
        for c in self.state.codes():
            if c not in held:
                n = self.state.qty.get(c, 0)
                self._record("reconcile", code=c, recorded=n)
                BOT_STATE.add_event("system", f"오버나잇 기록 정리: {self._name(c)} {n}주는 계좌에 없어 기록만 지웁니다 (손익 모름)")
                self.state.forget(c)
        base: Dict[str, Any] = {"side": "SELL", "day": today, "held": held}
        if not held:
            if sold:
                self._check_drawdown()
            return self._finish_sell({"status": "done" if sold else "none", **base, "sold": sold,
                                      "proceeds": proceeds_sum, "cost": cost_sum, "pnl": pnl, "left": {}})
        self._ensure_names(held)
        self._record("sell_plan", held=held)
        if self.limits.dry_run:
            for c, q in held.items():
                quote = self.broker.quote(c)
                self._record("dry_order", code=c, side="SELL", qty=q, price=quote.bid if quote else None)
            return self._finish_sell({"status": "dry_run", **base, "sold": {}, "proceeds": 0.0, "cost": 0.0, "pnl": 0.0,
                                      "left": held})
        log = self._trade("SELL", {c: 0 for c in held}, _at(self.now(), BUY_TIME))
        got: Dict[str, int] = {}
        amounts: Dict[str, float] = {}
        for c, q, p in log.fills:
            got[c] = got.get(c, 0) + q
            amounts[c] = amounts.get(c, 0.0) + q * p
        for c, q in got.items():
            cost_sum += self.state.sold_cost(c, q, amounts[c], fallback_avg=acct.avg.get(c))
            pnl += self.state.record_sell(c, q, amounts[c], commission_pct=self.limits.commission_pct,
                                          taxed=c in TAXED_CODES, fallback_avg=acct.avg.get(c))
            sold[c] = sold.get(c, 0) + q
            proceeds_sum += amounts[c]
        self._unconfirmed = {c: (b, p, acct.avg.get(c)) for c, (b, p) in log.unconfirmed.items()}
        status = "retry" if log.unconfirmed else ("done" if not log.left and not log.over else "partial")
        res = {"status": status, **base, "sold": sold, "proceeds": proceeds_sum, "cost": cost_sum, "pnl": pnl,
               "left": dict(log.left), "over": dict(log.over), "notes": dict(log.notes)}
        self._check_drawdown()
        return self._finish_sell(res)

    def _finish_sell(self, res: Dict[str, Any]) -> Dict[str, Any]:
        """아침 매도 결과 기록·이벤트·화면.

        판 몫이 있으면 주문 이벤트(지난밤 손익 - 판 몫 원가의 NIGHT_LOSS_ALERT_PCT% 이상 손실이면 외부 알림), 하나도 못
        팔고 남았으면 그날 처음 한 번만 알림 없는 이벤트 (09:30 경보는 세션 루프가 낸다).
        """
        self.last_sell = res
        self._record("result", **res, **self._totals())
        status = res["status"]
        if status == "dry_run":
            BOT_STATE.add_event("system", f"오버나잇 dry run - 아침 매도 계획 {self._desc(res['held'])} (주문 없음)")
        elif res.get("sold"):
            pnl, cum, cost = res["pnl"], self.state.cum_pnl, res.get("cost", 0.0)
            text = f"오버나잇 아침 매도 {self._desc(res['sold'])} - 지난밤 {pnl:+,.0f}원 (누적 {cum:+,.0f}원)"
            if res.get("left"):
                text += f" · 못 판 {self._desc(res['left'])} - 다시 시도"
            if status == "retry":
                text += " · 마지막 라운드 체결은 계좌를 다시 조회해 확인합니다"
            loss_alert = cost > 0 and pnl <= -NIGHT_LOSS_ALERT_PCT / 100 * cost
            BOT_STATE.add_event("order", text, ok=status == "done", notify=loss_alert)
        elif status in ("partial", "retry") and not self._sell_fail_noted:
            self._sell_fail_noted = True
            what = self._desc(res.get("left") or res["held"])
            text = (f"오버나잇 아침 매도 체결 확인 못 함 (라운드 뒤 계좌 조회 실패) - {what} 다시 확인합니다"
                    if status == "retry" else f"오버나잇 아침 매도 체결 없음 - {what} 다시 시도합니다")
            BOT_STATE.add_event("order", text, ok=False)
        BOT_STATE.update_overnight(**self.snapshot())
        return res

    def _check_drawdown(self) -> None:
        """누적 손익의 고점 대비 낙폭이 한도 이상이면 매수 중지 (상태 저장·이벤트 외부 알림)."""
        dd = self.state.drawdown_pct(self.limits.budget)
        limit = self.limits.max_drawdown_pct
        if self.state.halted or dd < limit:
            return
        reason = f"누적 {self.state.cum_pnl:+,.0f}원, 고점 대비 {dd:.1f}% ≥ {limit:g}%"
        self.state.halt(reason, self.now().isoformat(timespec="seconds"))
        self._record("halt", reason=reason, cum_pnl=self.state.cum_pnl, peak_pnl=self.state.peak_pnl, drawdown=dd)
        BOT_STATE.add_event("system", f"오버나잇 낙폭 한도 - {reason}. 오버나잇 매수 중지 (대시보드 '재개')", notify=True)

    # -- 15:12 매수 ------------------------------------------------------------

    def buy(self) -> Dict[str, Any]:
        """15:12 매수 - 120일선 위인 종목만, 예산 안에서 종목마다 목표 수량을 사서 밤을 넘긴다 (스펙 §4-2·§4-3).

        호가 없음·스프레드 초과·일봉 조회 실패(120일선 판단 못 함)는 다시 시도할 사유라 그 종목을 이번 시도에서 빼고, 살
        종목이 없으면 "retry"(세션이 60초 뒤 다시). 120일선 아래·일봉 부족·1주 > 1회 주문 상한은 그날 확정이라 그 종목 몫을
        비운다(모두 그렇다면 "trend_off" 또는 "partial"). 매수가능 조회 실패도 "retry". 그날 매수를 마치면(none·dry_run·
        done·partial·trend_off) 다시 사지 않는다. 정지로 끊기면 "stopped" (그날 매수 표시 안 함 - 다시 시작하면 남은 몫만 산다).

        Returns:
            status("blocked" 상태 파일 깨짐 | "disabled" 세션 중 꺼짐 | "halted" | "done_today" | "retry" | "none" |
            "trend_off" | "dry_run" | "done" | "partial" | "stopped"), side, day, budget, targets, bought, cost, left,
            notes, trend.
        """
        today = self._today()
        base: Dict[str, Any] = {"side": "BUY", "day": today}
        if self.state.broken:
            return {"status": "blocked", **base}
        if not self.enabled:
            if not self._disabled_noted:
                self._disabled_noted = True
                BOT_STATE.add_event("system", "오버나잇이 설정에서 꺼져 오늘은 사지 않습니다 (남은 보유가 있으면 직접 확인하세요)")
            return {"status": "disabled", **base}
        if self.state.halted:
            if not self._halt_noted:
                self._halt_noted = True
                BOT_STATE.add_event("system", f"오버나잇 낙폭 한도로 정지 중 ({self.state.halt_reason}) - 오늘 사지 않습니다 "
                                              "(대시보드 '재개')")
            return {"status": "halted", **base}
        if self.state.last_buy_day == today:
            return {"status": "done_today", **base}
        acct = self.broker.account()
        if acct is None:
            return {"status": "retry", **base, "notes": {"계좌": "계좌 조회 실패"}}
        if self._unconfirmed:  # 아침 매도에서 확인 못 한 라운드가 아직 남았으면 먼저 정산 (낙폭 한도도 다시 본다)
            sold, proceeds, cost, pnl = self._settle_unconfirmed(acct)
            if sold:
                self._finish_sell({"status": "done", "side": "SELL", "day": today, "held": {}, "sold": sold,
                                   "proceeds": proceeds, "cost": cost, "pnl": pnl, "left": {}})
                self._check_drawdown()
                if self.state.halted:
                    return {"status": "halted", **base}
        asks: Dict[str, int] = {}
        notes: Dict[str, str] = {}
        trend: Dict[str, Dict[str, Any]] = {}
        temporary = capped = False
        for c in self.limits.codes:
            q = self.broker.quote(c)
            if q is None or q.spread_pct() > SPREAD_MAX_PCT:
                notes[c] = "호가 없음" if q is None else f"스프레드 {q.spread_pct():.2f}%"
                temporary = True
                continue
            tr = self._trend(c, q.price)
            if tr is None:
                notes[c] = "일봉 조회 실패 - 120일선 판단 못 함"
                temporary = True
                continue
            trend[c] = tr
            if not tr["above"]:
                continue
            if q.ask > self.order_cap:
                notes[c] = (f"1주 가격 {q.ask:,}원 > 1회 주문 상한 {self.order_cap:,}원 - 대시보드에서 상한을 올리거나 "
                            "종목을 바꾸세요")
                capped = True
                continue
            asks[c] = q.ask
        base["trend"] = trend
        if not asks:
            if temporary:
                if not self._trend_fail_noted and any("일봉" in n for n in notes.values()):
                    self._trend_fail_noted = True
                    BOT_STATE.add_event("system", f"오버나잇 120일선 판단용 일봉 조회 실패 - {ACCOUNT_RETRY_SEC}초 뒤 다시 "
                                                  f"({EXEC_DEADLINE} 까지)")
                return {"status": "retry", **base, "notes": notes}
            self.state.mark_bought(today)
            return self._finish_buy({"status": "partial" if capped else "trend_off", **base, "budget": 0, "targets": {},
                                     "bought": {}, "cost": 0.0, "left": {}, "notes": notes})
        first = next(iter(asks))
        cash = self._buyable(first, asks[first])
        if cash is None:
            return {"status": "retry", **base, "notes": {**notes, "매수가능": BUYABLE_FAIL_NOTE}}
        held = {c: acct.qty.get(c, 0) for c in self.limits.codes}
        held_value = {c: float(acct.value.get(c, 0)) for c in self.limits.codes}
        targets = buy_targets(self.limits.codes, asks, held_value, cash, self.limits.budget)
        budget = min(float(self.limits.budget), cash + sum(held_value.values()))
        self._record("buy_plan", budget=round(budget), cash=cash, asks=asks, held=held, targets=targets, notes=notes,
                     trend=trend)
        base.update(budget=round(budget), targets=targets)
        goal = {c: held[c] + n for c, n in targets.items() if n > 0}
        if not goal:
            self.state.mark_bought(today)
            return self._finish_buy({"status": "partial" if notes else "none", **base, "bought": {}, "cost": 0.0,
                                     "left": {}, "notes": notes})
        if self.limits.dry_run:
            for c, n in targets.items():
                if n > 0:
                    self._record("dry_order", code=c, side="BUY", qty=n, price=asks[c])
            self.state.mark_bought(today)
            return self._finish_buy({"status": "dry_run", **base, "bought": {}, "cost": 0.0, "left": {}, "notes": notes})
        log = self._trade("BUY", goal, _at(self.now(), EXEC_DEADLINE))
        bought: Dict[str, int] = {}
        cost: Dict[str, float] = {}
        for c, q, p in log.fills:
            bought[c] = bought.get(c, 0) + q
            cost[c] = cost.get(c, 0.0) + q * p
        for c, q in bought.items():
            self.state.record_buy(c, q, cost[c])
        notes.update(log.notes)
        if self.stop_requested():
            status = "stopped"
        elif not bought and log.notes and all(n == BUYABLE_FAIL_NOTE for n in log.notes.values()):
            return {"status": "retry", **base, "notes": notes}  # 매수가능 조회만 실패 - 그날 매수를 마친 것이 아니다
        else:
            status = "done" if not log.left and not log.over and not notes else "partial"
            self.state.mark_bought(today)
        return self._finish_buy({"status": status, **base, "bought": bought, "cost": sum(cost.values()),
                                 "left": dict(log.left), "over": dict(log.over), "notes": notes})

    def _trend_text(self, trend: Mapping[str, Mapping[str, Any]]) -> str:
        """'TIGER 200 82,055원 ≤ 120일 평균 110,234원, …' (판단 못 한 종목은 사유)."""
        parts = []
        for c, t in trend.items():
            if t.get("ma") is None:
                parts.append(f"{self._name(c)} {t.get('reason', '판단 못 함')}")
            else:
                sign = ">" if t["above"] else "≤"
                parts.append(f"{self._name(c)} {t['price']:,}원 {sign} {TREND_MA_DAYS}일 평균 {t['ma']:,.0f}원")
        return ", ".join(parts) or "없음"

    def _finish_buy(self, res: Dict[str, Any]) -> Dict[str, Any]:
        """매수 결과 기록·이벤트·화면."""
        self.last_buy = res
        self._record("result", **res, **self._totals())
        status = res["status"]
        if status == "dry_run":
            BOT_STATE.add_event("system", f"오버나잇 dry run - 매수 계획 {self._desc(res['targets'])} (주문 없음)")
        elif status == "trend_off":
            BOT_STATE.add_event("system", f"오버나잇 매수 없음 - {TREND_MA_DAYS}일선 아래 ({self._trend_text(res['trend'])})")
        elif status == "none":
            BOT_STATE.add_event("system", f"오버나잇 매수 없음 - 예산 {res['budget']:,}원으로 살 수 있는 주식이 없습니다")
        else:
            text = f"오버나잇 매수 [{status}] {self._desc(res['bought'])} · {res['cost']:,.0f}원"
            if res["notes"]:
                text += " · " + ", ".join(f"{self._name(c)}: {n}" for c, n in res["notes"].items())
            BOT_STATE.add_event("order", text, ok=status == "done", notify=status in ("done", "partial"))
        BOT_STATE.update_overnight(**self.snapshot())
        return res

    def _totals(self) -> Dict[str, Any]:
        """누적 손익·고점·낙폭(예산 대비 %)·한도 - result 기록(보고서 절)과 화면이 같이 쓴다."""
        s = self.state
        return {"cum_pnl": round(s.cum_pnl), "peak_pnl": round(s.peak_pnl),
                "drawdown": round(s.drawdown_pct(self.limits.budget), 2), "dd_limit": self.limits.max_drawdown_pct}

    def snapshot(self) -> Dict[str, Any]:
        """화면용 현황 (`BOT_STATE.update_overnight`)."""
        s = self.state
        return {"codes": list(self.limits.codes), "held": dict(s.qty), **self._totals(),
                "halted": s.halted, "halt_reason": s.halt_reason,
                "last_buy_day": s.last_buy_day, "last_sell": self.last_sell, "last_buy": self.last_buy,
                "dry_run": self.limits.dry_run, "broken": s.broken, "enabled": self.enabled,
                "names": {c: self._name(c) for c in sorted(set(self.limits.codes) | set(s.qty))}}


async def run_overnight(runner: Any, stop_event: asyncio.Event, kill_event: asyncio.Event, *,
                        now: Callable[[], datetime] = datetime.now,
                        refresh: Optional[Callable[[Any], None]] = None, tick_sec: float = 2.0) -> str:
    """초단타 세션 안의 오버나잇 일정 (블로킹 호출은 asyncio.to_thread). 예외는 로그·오류 이벤트만 - 세션을 깨지 않는다.

    BUY_TIME 전에는 다 팔 때까지 아침 매도(실패면 계좌 조회 실패는 60초·그 밖은 300초 뒤 다시, SELL_DEADLINE 이 지나도록
    못 팔면 오류 이벤트 한 번). BUY_TIME~EXEC_DEADLINE 에 매수 한 번(retry 면 60초 뒤 다시). EXEC_DEADLINE 이 지나면
    그날은 사지 않는다. 정지 요청이나 실행기 정지(`runner.stop()` - 장이 일찍 끝난 세션 정리)면 "stopped".

    Args:
        runner: 실행기 (`OvernightRunner` 또는 같은 메서드를 가진 가짜).
        stop_event: 정지 요청.
        kill_event: 킬 스위치 발동 신호.
        now: 현재 시각 (테스트 시계).
        refresh: 매 회 실행기에 최신 설정을 넣는 콜백.
        tick_sec: 루프 간격(초).

    Returns:
        매수 status, 또는 "stopped" | "kill_switch" | "late" | "error".
    """
    try:
        return await _overnight_loop(runner, stop_event, kill_event, now, refresh, tick_sec)
    except Exception:
        logger.exception("오버나잇 작업 예외 - 초단타 세션은 계속합니다")
        BOT_STATE.add_event("error", "오버나잇 작업 오류 - 오늘 오버나잇은 멈춥니다 (초단타는 계속, 로그 확인)", notify=True)
        return "error"


async def _overnight_loop(runner: Any, stop_event: asyncio.Event, kill_event: asyncio.Event,
                          now: Callable[[], datetime], refresh: Optional[Callable[[Any], None]],
                          tick_sec: float) -> str:
    """`run_overnight` 의 몸통 (예외는 부르는 쪽이 받는다)."""
    if runner.state.broken:
        BOT_STATE.add_event("error", "오버나잇 상태 파일이 깨져 오늘은 사지 않습니다 (아침 매도는 합니다) - 파일을 고치거나 "
                                     "지우세요", notify=True)
    BOT_STATE.update_overnight(**runner.snapshot())
    names: Dict[str, str] = getattr(runner, "names", {})
    sold_out = alarmed = False
    next_sell: Optional[datetime] = None
    next_buy: Optional[datetime] = None
    while True:
        if kill_event.is_set():
            return "kill_switch"
        if stop_event.is_set() or runner.stop_requested():
            return "stopped"
        if refresh is not None:
            refresh(runner)
        t = now()
        hhmm = t.strftime("%H:%M")
        if hhmm < BUY_TIME:
            if not sold_out and (next_sell is None or t >= next_sell):
                res = await asyncio.to_thread(runner.sell_all)
                status = res.get("status")
                if status in ("none", "dry_run", "done"):
                    sold_out = True
                else:
                    next_sell = t + timedelta(seconds=ACCOUNT_RETRY_SEC if status == "retry" else SELL_RETRY_SEC)
                    if hhmm >= SELL_DEADLINE and not alarmed:
                        alarmed = True
                        left = ", ".join(f"{names.get(c, c)} {q}주" for c, q in (res.get("left") or {}).items())
                        BOT_STATE.add_event("error", f"오버나잇 보유를 {SELL_DEADLINE}까지 다 팔지 못했습니다 - "
                                                     f"{SELL_RETRY_SEC // 60}분마다 다시 (남은 {left or '확인 못 함'})",
                                            notify=True)
        elif hhmm >= EXEC_DEADLINE:
            BOT_STATE.add_event("system", f"오버나잇 매수 시각({BUY_TIME}~{EXEC_DEADLINE})이 지나 오늘은 사지 않습니다")
            return "late"
        elif next_buy is None or t >= next_buy:
            res = await asyncio.to_thread(runner.buy)
            if res.get("status") != "retry":
                return str(res.get("status"))
            next_buy = t + timedelta(seconds=ACCOUNT_RETRY_SEC)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=tick_sec)
        except asyncio.TimeoutError:
            pass
