"""검토 판단 JSONL 로그 (사후 성과 검증용). 한 줄 = 시그널 1건."""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from .context import TradeContext
from .reviewers import ReviewDecision

logger = logging.getLogger(__name__)
MAX_BYTES = 20 * 1024 * 1024  # 넘으면 .1 로 돌리고 새 파일


class DecisionLogger:
    """검토 판단을 JSONL 로 추가 기록한다 (스레드 안전, MAX_BYTES 초과 시 .1 로 한 번 돌림)."""

    def __init__(self, path: str | Path) -> None:
        """
        Args:
            path: 기록 파일 경로 (폴더는 첫 기록 때 만든다).
        """
        self.path = Path(path)
        self._lock = threading.Lock()

    def write(self, ctx: TradeContext, decision: ReviewDecision, extra: Optional[Dict[str, Any]] = None) -> None:
        """판단 1건을 기록한다. 실패는 로그만 남기고 삼킨다 (기록 실패가 매매를 막지 않게).

        Args:
            ctx: 검토에 쓴 시장 스냅샷.
            decision: 검토 결과.
            extra: 레코드 최상위에 합칠 추가 필드.
        """
        record = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "context": ctx.to_dict(),
            "decision": {
                "approved": decision.approved,
                "confidence": decision.confidence,
                "source": decision.source,
                "reasons": decision.reasons,
                "latency_ms": round(decision.latency_ms, 1),
            },
        }
        if extra:
            record.update(extra)
        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                # is_file: 경로가 폴더면 순환하지 않는다 (POSIX 에서는 os.replace 가 폴더를 통째로 옮겨 버린다)
                if self.path.is_file() and self.path.stat().st_size > MAX_BYTES:
                    try:  # 직전 1개만 보관. 대시보드가 읽는 중이면(Windows) 실패 → 이번 기록은 그대로 이어 쓴다
                        os.replace(self.path, self.path.with_name(self.path.name + ".1"))
                    except OSError as e:
                        logger.warning("검토 로그 순환 실패 - 다음 기록 때 다시 시도: %s", e)
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except (OSError, TypeError, ValueError) as e:  # 로그 실패가 매매를 막지 않도록
            logger.error("검토 로그 기록 실패: %s", e)
