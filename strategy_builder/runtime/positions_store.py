"""
봇 포지션 저장소 - 재시작해도 봇이 자기 포지션을 이어 가게 한다 (config/bot_positions.<env>.json, git 제외)

담는 것: 종목별 봇 포지션(엔진 Position 필드), 결과가 확인 안 된 주문(응답 없이 끝난 주문 - 다음 세션 시작 때 잔고로
확정), 그날 킬 스위치 기준 자산과 실현손익 합(같은 날 재시작해도 기준·하루 손실 한도가 0 부터 다시 시작하지 않게).

- 엔진은 이 파일을 모른다. main 이 바뀔 때마다 옮겨 적고, 세션 시작 때 잔고와 대조해 엔진에 되돌린다.
- 쓰기는 통째로 임시 파일 → 이름 바꾸기(원자 저장). 워커 스레드 여러 개가 부르므로 잠금으로 줄 세운다.
- 저장 실패는 로그만 남긴다 (기록 때문에 매매·청산을 멈추지 않는다). 깨진 파일은 빈 것으로 시작하고 오류를 남긴다.
- 경로: BOT_POSITIONS_PATH(테스트·이전용) 또는 config/bot_positions.<demo|real>.json.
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
    """저장 파일 경로 (BOT_POSITIONS_PATH > config/bot_positions.<현재 프로필>.json, 상대 경로는 프로젝트 기준)."""
    raw = env_str("BOT_POSITIONS_PATH")
    if raw:
        p = Path(raw)
        return p if p.is_absolute() else PROJECT_ROOT / p
    return PROJECT_ROOT / "config" / f"bot_positions.{current()}.json"


def _num(v: Any) -> Optional[float]:
    """유한한 숫자면 float, 아니면 None (bool 제외)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v) if math.isfinite(v) else None


class PositionStore:
    """봇 포지션·확정 안 된 주문·그날 킬 스위치 기준·실현손익 저장 (계좌 하나 = 파일 하나).

    Attributes:
        positions: {종목코드: 엔진 Position dict}.
        unresolved: {종목코드: 결과 확인 안 된 주문 dict (side·kind·qty·price·ts·pre_qty·reason)}.
        day: kill_baseline·pnl_today 의 날짜 (YYYY-MM-DD).
        kill_baseline: 그날 처음 정한 킬 스위치 기준 총평가금액.
        pnl_today: 그날 초단타 실현손익 합(추정, 원).
    """

    def __init__(self, path: Optional[Path] = None) -> None:
        """빈 저장소 (파일은 load 로 읽는다).

        Args:
            path: 저장 파일 (None 이면 `default_path`).
        """
        self.path = Path(path) if path else default_path()
        self._lock = threading.Lock()
        self.positions: Dict[str, Dict[str, Any]] = {}
        self.unresolved: Dict[str, Dict[str, Any]] = {}
        self.day: Optional[str] = None
        self.kill_baseline: Optional[float] = None
        self.pnl_today = 0.0

    def load(self) -> "PositionStore":
        """파일을 읽는다. 없으면 빈 상태, 깨졌거나 형식이 틀리면 오류 로그를 남기고 빈 상태로 시작한다.

        Returns:
            self (``PositionStore().load()`` 로 쓰게).
        """
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return self
        except (OSError, ValueError) as e:
            logger.error("봇 포지션 파일을 읽지 못해 빈 상태로 시작합니다 (%s): %s - 계좌를 직접 확인하세요", self.path, e)
            return self
        if not isinstance(data, dict):
            logger.error("봇 포지션 파일 형식이 틀려 빈 상태로 시작합니다 (%s)", self.path)
            return self
        for name in ("positions", "unresolved"):
            raw = data.get(name)
            getattr(self, name).update({str(k): v for k, v in (raw.items() if isinstance(raw, dict) else [])
                                        if isinstance(v, dict)})
        self.day = data.get("day") if isinstance(data.get("day"), str) else None
        self.kill_baseline = _num(data.get("kill_baseline"))
        self.pnl_today = _num(data.get("pnl_today")) or 0.0
        return self

    # -- 쓰기 (바뀔 때마다 저장) ------------------------------------------------

    def set_code(self, code: str, position: Optional[Dict[str, Any]], unresolved: Optional[Dict[str, Any]]) -> None:
        """한 종목의 봇 포지션·확정 안 된 주문을 바꾸고 저장한다 (None 이면 지움).

        Args:
            code: 종목코드.
            position: 엔진 Position dict 또는 None.
            unresolved: 결과 확인 안 된 주문 dict 또는 None.
        """
        with self._lock:
            for table, value in ((self.positions, position), (self.unresolved, unresolved)):
                if value is None:
                    table.pop(code, None)
                else:
                    table[code] = value
            self._save_locked()

    def start_day(self, day: str) -> None:
        """그날 값(킬 스위치 기준·실현손익)의 날짜를 맞춘다. 날짜가 바뀌었으면 비우고 저장한다 (포지션은 유지).

        Args:
            day: 오늘 (YYYY-MM-DD).
        """
        with self._lock:
            if self.day == day:
                return
            self.day, self.kill_baseline, self.pnl_today = day, None, 0.0
            self._save_locked()

    def set_kill_baseline(self, value: float) -> None:
        """그날 킬 스위치 기준 총평가금액을 저장한다 (같은 날 재시작하면 이 값을 기준으로)."""
        with self._lock:
            self.kill_baseline = float(value)
            self._save_locked()

    def set_pnl_today(self, value: float) -> None:
        """그날 초단타 실현손익 합(앞 세션 포함)을 저장한다."""
        with self._lock:
            self.pnl_today = float(value)
            self._save_locked()

    def _save_locked(self) -> None:
        """통째로 원자 저장 (잠금은 호출부가 쥔다). 실패는 로그만 - 기록 때문에 매매를 멈추지 않는다."""
        data = {"saved_at": datetime.now().isoformat(timespec="seconds"), "day": self.day,
                "kill_baseline": self.kill_baseline, "pnl_today": round(self.pnl_today, 1),
                "positions": self.positions, "unresolved": self.unresolved}
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as e:
            logger.error("봇 포지션 파일 저장 실패 (%s): %s - 재시작하면 이 변경을 모릅니다", self.path, e)
            with contextlib.suppress(OSError):  # 쓰다 만 임시 파일 정리 (잠겨 있으면 다음 저장이 덮어쓴다)
                tmp.unlink(missing_ok=True)
