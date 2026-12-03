"""
자산배분(alloc) 상태 파일 - 낙폭 한도용 고점, 정지 상태, 마지막 재조정 날짜 (config/alloc_state.<env>.json, git 제외)

- 자산배분은 매일 '목표 vs 실제 계좌'로 다시 계산하므로 포지션을 저장하지 않는다. 남기는 것은 날을 넘어 이어져야 하는
  고점(낙폭 계산 기준)·정지 상태(사람이 '재개'할 때까지 유지)·그날 재조정을 이미 했는지뿐이다.
- 쓰기는 임시 파일 → 이름 바꾸기(원자 저장), 잠금으로 줄 세운다. 저장 실패는 로그만 남긴다.
- 깨진 파일은 빈 상태로 시작하고 오류를 남긴다 (고점이 없으면 다음 측정값이 고점이 된다).
- 고점마다 그 고점을 잰 설정 `news_enabled`(위성 ETF 가 대상 종목이었는지)를 함께 남긴다 - 봇이 멈춘 사이 설정을 바꿔도
  다음 세션의 실행기가 그 설정에서 시작해 첫 계좌 조회 때 고점을 조정하게 (가짜 낙폭 청산 방지, MEMORY §3-9).
- 경로: ALLOC_STATE_PATH(테스트·이전용) 또는 config/alloc_state.<demo|real>.json.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from strategy_builder.envutil import env_str

from .profile import PROJECT_ROOT, current

logger = logging.getLogger(__name__)


def default_path() -> Path:
    """상태 파일 경로 (ALLOC_STATE_PATH > config/alloc_state.<현재 프로필>.json, 상대 경로는 프로젝트 기준)."""
    raw = env_str("ALLOC_STATE_PATH")
    if raw:
        p = Path(raw)
        return p if p.is_absolute() else PROJECT_ROOT / p
    return PROJECT_ROOT / "config" / f"alloc_state.{current()}.json"


def _num(v: Any) -> Optional[float]:
    """유한한 숫자면 float, 아니면 None (bool 제외)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v) if math.isfinite(v) else None


def _text(v: Any) -> Optional[str]:
    """문자열이면 그대로, 아니면 None."""
    return v if isinstance(v, str) else None


class AllocState:
    """자산배분 상태 (계좌 하나 = 파일 하나). 바꾸는 메서드는 바로 저장한다.

    Attributes:
        peak: 낙폭 기준 고점 자산(원, 없으면 None).
        peak_date: 고점 날짜.
        peak_news_enabled: 고점을 잰 설정 `news_enabled` (True = 위성 ETF 포함 자산). 고점이 없으면 None,
            이 기록이 없는 예전 파일의 고점은 False (뉴스 기능 전에는 위성이 대상 종목이 아니었다).
        halted: 낙폭 한도로 멈췄는지 (사람이 resume 할 때까지 True).
        halted_at: 멈춘 시각 (ISO).
        halt_reason: 멈춘 사유 문구.
        last_rebalance: 마지막으로 재조정(또는 '재조정 없음'·dry run 판단)을 마친 날짜 YYYY-MM-DD.
    """

    def __init__(self, path: Optional[Path] = None) -> None:
        """빈 상태 (파일은 load 로 읽는다).

        Args:
            path: 상태 파일 (None 이면 `default_path`).
        """
        self.path = Path(path) if path else default_path()
        self._lock = threading.Lock()
        self.peak: Optional[float] = None
        self.peak_date: Optional[str] = None
        self.peak_news_enabled: Optional[bool] = None
        self.halted = False
        self.halted_at: Optional[str] = None
        self.halt_reason = ""
        self.last_rebalance: Optional[str] = None

    def load(self) -> "AllocState":
        """파일을 읽는다. 없으면 빈 상태, 깨졌거나 형식이 틀리면 오류 로그를 남기고 빈 상태로 시작한다.

        Returns:
            self (``AllocState().load()`` 로 쓰게).
        """
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return self
        except (OSError, ValueError) as e:
            logger.error("자산배분 상태 파일을 읽지 못해 빈 상태로 시작합니다 (%s): %s - 고점이 다시 정해집니다", self.path, e)
            return self
        if not isinstance(data, dict):
            logger.error("자산배분 상태 파일 형식이 틀려 빈 상태로 시작합니다 (%s)", self.path)
            return self
        self.peak = _num(data.get("peak"))
        self.peak_date = _text(data.get("peak_date"))
        flag = data.get("peak_news_enabled")
        # 고점이 있는데 기록이 없거나 형식이 틀리면 False - 기능 이전 파일의 고점은 위성 없이 잰 값이다
        self.peak_news_enabled = None if self.peak is None else (flag if isinstance(flag, bool) else False)
        self.halted = data.get("halted") is True
        self.halted_at = _text(data.get("halted_at"))
        self.halt_reason = _text(data.get("halt_reason")) or ""
        self.last_rebalance = _text(data.get("last_rebalance"))
        return self

    def to_dict(self) -> Dict[str, Any]:
        """화면·저장용 사본."""
        return {"peak": self.peak, "peak_date": self.peak_date, "peak_news_enabled": self.peak_news_enabled,
                "halted": self.halted, "halted_at": self.halted_at, "halt_reason": self.halt_reason,
                "last_rebalance": self.last_rebalance}

    # -- 읽기 -----------------------------------------------------------------

    def drawdown(self, equity: float) -> Optional[float]:
        """고점 대비 낙폭(%, 양수 = 하락). 고점이 없으면 None, 고점 위면 0."""
        if not self.peak:
            return None
        return max(0.0, (1 - equity / self.peak) * 100)

    # -- 쓰기 (바뀔 때마다 저장) ------------------------------------------------

    def update_peak(self, equity: float, day: str, news_enabled: bool) -> None:
        """자산이 고점보다 높으면(또는 고점이 없으면) 고점으로 올린다 (고점을 바꿀 때만 잰 설정도 함께 남긴다).

        Args:
            equity: 지금 자산배분 자산(원).
            day: 날짜 YYYY-MM-DD.
            news_enabled: 이 자산을 잰 설정 `news_enabled` (위성 ETF 포함 여부).
        """
        with self._lock:
            if self.peak is None or equity > self.peak:
                self.peak, self.peak_date, self.peak_news_enabled = float(equity), day, bool(news_enabled)
                self._save_locked()

    def rebase_peak(self, factor: float, day: str, news_enabled: bool) -> None:
        """고점을 같은 비율로 다시 잡는다 - 자산을 재는 대상 종목이 바뀔 때(뉴스 설정 전환으로 위성이 들고 남) 낙폭을 그대로 두려고.

        고점이 없으면 아무것도 안 한다. 조정한 고점이 양의 유한값이 아니면(대상 종목 자산이 0 이 됨) 고점을 비운다 -
        다음 측정값이 고점이 된다 (0원 고점으로 낙폭을 재지 않게).

        Args:
            factor: 새 대상 종목 자산 ÷ 예전 대상 종목 자산 (같은 계좌 조회로 잰 값).
            day: 조정한 날짜 YYYY-MM-DD (고점 날짜가 된다).
            news_enabled: 조정한 고점이 따르는 새 설정 `news_enabled`.
        """
        with self._lock:
            if self.peak is None:
                return
            new = self.peak * factor
            if math.isfinite(new) and new > 0:
                self.peak, self.peak_date, self.peak_news_enabled = new, day, bool(news_enabled)
            else:
                self.peak, self.peak_date, self.peak_news_enabled = None, None, None
            self._save_locked()

    def mark_peak_news_enabled(self, news_enabled: bool) -> None:
        """고점 값은 그대로 두고 그 고점이 따르는 설정 `news_enabled` 만 바꾼다.

        위성 보유가 없어 전환 전후 자산이 같을 때(또는 비율을 잴 수 없을 때) 쓴다 - 다음 세션이 예전 설정에서 시작해
        그사이 생긴 위성 보유로 고점을 엉뚱하게 조정하지 않게. 고점이 없거나 이미 같은 설정이면 아무것도 안 한다.

        Args:
            news_enabled: 지금 설정 `news_enabled`.
        """
        with self._lock:
            if self.peak is None or self.peak_news_enabled is bool(news_enabled):
                return
            self.peak_news_enabled = bool(news_enabled)
            self._save_locked()

    def mark_rebalanced(self, day: str) -> None:
        """그날 재조정 판단을 마쳤다고 기록한다 (같은 날 재시작해도 다시 하지 않게)."""
        with self._lock:
            self.last_rebalance = day
            self._save_locked()

    def halt(self, reason: str, now: str) -> None:
        """낙폭 한도로 정지 (사람이 resume 할 때까지 유지)."""
        with self._lock:
            self.halted, self.halted_at, self.halt_reason = True, now, reason
            self._save_locked()

    def resume(self, equity: float, day: str, news_enabled: bool) -> None:
        """정지를 풀고 고점을 지금 자산으로 다시 잡는다 (대시보드 '재개' - 입출금으로 어긋난 고점도 이걸로 맞춘다).

        Args:
            equity: 지금 자산배분 자산(원) - 새 고점.
            day: 날짜 YYYY-MM-DD.
            news_enabled: 이 자산을 잰 설정 `news_enabled` (지금 저장된 설정).
        """
        with self._lock:
            self.halted, self.halted_at, self.halt_reason = False, None, ""
            self.peak, self.peak_date, self.peak_news_enabled = float(equity), day, bool(news_enabled)
            self._save_locked()

    def _save_locked(self) -> None:
        """통째로 원자 저장 (잠금은 호출부가 쥔다). 실패는 로그만."""
        data = {"saved_at": datetime.now().isoformat(timespec="seconds"), **self.to_dict()}
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as e:
            logger.error("자산배분 상태 파일 저장 실패 (%s): %s - 재시작하면 이 변경을 모릅니다", self.path, e)
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
