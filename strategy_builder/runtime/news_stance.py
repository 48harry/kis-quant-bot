"""
뉴스 스탠스 파일 계층 - 스탠스 파일 읽기(mtime 캐시)·계좌별 '오늘 끄기' 상태·상태 바뀜 이벤트·원자 저장과 이력

검증·세기 계산은 `strategies/news.py`(순수 로직)가 하고, 여기는 파일과 시계만 다룬다. 설계 §1 (경로)·§9 (실패 처리).

- 스탠스 파일은 하나(`config/news_stance.json`)를 모의·실전이 같이 읽는다. 끄기 상태(`config/news_override.<env>.json`)는 계좌별.
- 읽기(`NewsStanceStore.view`)는 어떤 오류든 봇을 깨뜨리지 않는다: 파일 없음 = `none`, 읽기·검증 실패 = `invalid`
  (사유 포함), 오래됨 = `stale` - 모두 중립(스탠스 없음)이다. 실패 결과는 캐시하지 않아 다음 확인에서 다시 읽는다.
  설정이 꺼져 있거나(`disabled`) 오늘 껐어도(`disabled_today`) 파일은 읽어 정상이면 내용을 싣는다 - 적용은 안 하지만
  화면이 오늘의 스탠스를 보여 줄 수 있게 (파일 문제는 reason 에).
- 쓰기(`write_stance`)는 검증을 통과한 것만 임시 파일 → 이름 바꾸기로 저장하고(반쯤 쓴 파일을 읽히지 않게),
  저장한 버전마다 `logs/news/stance-<날짜>.jsonl` 에 한 줄을 남긴다(반영 vs 미반영 평가용 연구 데이터).
- 시각: '오늘'은 서울 날짜. 시간대 없는 시각(`datetime.now`)은 서울 현지 시각으로 본다.
- 경로: NEWS_STANCE_PATH·NEWS_OVERRIDE_PATH·NEWS_LOG_DIR (테스트·이전용, 상대 경로는 프로젝트 기준). 호출 때마다 다시 정한다.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from strategy_builder.envutil import env_str
from strategy_builder.strategies.news import (
    SEOUL, STALE_WEEKDAYS, Stance, StanceError, factor_intensities, format_intensities, is_stale, parse_stance,
)

from .profile import PROJECT_ROOT, current
from .state import BOT_STATE

logger = logging.getLogger(__name__)

# 상태 값 (StanceView.status)
ACTIVE = "active"
DISABLED_TODAY = "disabled_today"
DISABLED = "disabled"
NONE = "none"
STALE = "stale"
INVALID = "invalid"

# 상태 → 화면 이름 (설계 §8) - 대시보드 API 와 `scripts/news_stance.py show` 가 같은 표를 쓴다
STATUS_LABELS: Dict[str, str] = {
    ACTIVE: "적용 중", DISABLED_TODAY: "오늘 끔", DISABLED: "설정 꺼짐", NONE: "없음", STALE: "오래됨", INVALID: "형식 오류",
}

# 이름 바꾸기 재시도 - Windows 는 읽는 쪽이 파일을 열고 있으면 PermissionError (총 5번, 0.2초 간격)
_REPLACE_ATTEMPTS = 5
_REPLACE_WAIT_SEC = 0.2
_sleep: Callable[[float], None] = time.sleep  # 테스트가 실제로 기다리지 않게 바꾼다

# 꺼진 상태에서 파일이 정상이 아닐 때 reason 앞에 붙이는 말 (none 은 reason 이 비어 이 말만 남는다)
_OFF_PROBLEM = {NONE: "스탠스 파일 없음", STALE: "오래됨: ", INVALID: "형식 오류: "}

# 파일을 본 적이 있는 상태 - 여기서 none 이 되면 '파일이 사라졌다'는 이벤트를 낸다
_SEEN_FILE = (ACTIVE, STALE, INVALID)


def _env_path(name: str, default: Path) -> Path:
    """환경변수 경로 (비었으면 default, 상대 경로는 프로젝트 기준).

    Args:
        name: 환경변수 이름.
        default: 환경변수가 없을 때의 경로.

    Returns:
        경로.
    """
    raw = env_str(name)
    if not raw:
        return default
    p = Path(raw)
    return p if p.is_absolute() else PROJECT_ROOT / p


def stance_path() -> Path:
    """스탠스 파일 경로 (NEWS_STANCE_PATH > config/news_stance.json). 모의·실전이 같은 파일을 읽는다."""
    return _env_path("NEWS_STANCE_PATH", PROJECT_ROOT / "config" / "news_stance.json")


def override_path() -> Path:
    """'오늘 끄기' 상태 파일 경로 (NEWS_OVERRIDE_PATH > config/news_override.<현재 프로필>.json)."""
    return _env_path("NEWS_OVERRIDE_PATH", PROJECT_ROOT / "config" / f"news_override.{current()}.json")


def news_log_dir() -> Path:
    """스탠스 이력(stance-날짜.jsonl)·브리핑을 남기는 폴더 (NEWS_LOG_DIR > logs/news)."""
    return _env_path("NEWS_LOG_DIR", PROJECT_ROOT / "logs" / "news")


@dataclass(frozen=True)
class StanceView:
    """지금 스탠스가 어떤 상태이고 얼마나 반영되는가 (한 시점의 읽기 결과).

    Attributes:
        status: active(적용 중) / disabled_today(오늘 끔) / disabled(설정 꺼짐) / none(파일 없음) / stale(오래됨) /
            invalid(읽기·검증 실패). active 가 아니면 중립이다.
        reason: invalid·stale 의 사유 문구. 꺼진 상태(disabled*)에서 파일이 정상이 아니면 그 문제
            ("스탠스 파일 없음" / "오래됨: …" / "형식 오류: …"). 그 밖에는 빈 문자열.
        stance: 검증된 스탠스 (active·stale, 그리고 꺼진 상태에서 파일이 정상일 때 - 화면이 끈 동안에도 오늘의 스탠스를
            보여 줄 수 있게. 그 밖에는 None).
        alloc: 자산배분용 요인 세기 G (지속성 가중, active 이거나 꺼진 상태에서 파일이 정상일 때만 - 꺼져 있으면
            호출부는 적용하지 않는다). 뉴스 스탠스는 자산배분 전용이다 (초단타는 2026-10-29 부터 시장 스탠스).
    """

    status: str
    reason: str = ""
    stance: Optional[Stance] = None
    alloc: Dict[str, float] = field(default_factory=dict)

    @property
    def active(self) -> bool:
        """스탠스를 반영해야 하는 상태인가 (status 가 active)."""
        return self.status == ACTIVE


def _failure_reason(exc: Exception) -> str:
    """읽기·검증 실패를 사람이 읽을 사유 문구로 바꾼다.

    Args:
        exc: 파일 읽기·JSON 해석·검증·세기 계산 중에 난 예외.

    Returns:
        사유 문구 (검증 위반은 StanceError 문장 그대로).
    """
    if isinstance(exc, StanceError):
        return str(exc)
    if isinstance(exc, json.JSONDecodeError):
        return f"스탠스 파일이 올바른 JSON 이 아닙니다: {exc}"
    if isinstance(exc, OSError):
        return f"스탠스 파일을 읽지 못했습니다: {exc}"
    return f"{type(exc).__name__}: {exc}"


class NewsStanceStore:
    """스탠스 파일 읽기(캐시)·'오늘 끄기' 상태·상태 바뀜 이벤트. 스레드 안전 (잠금 하나).

    경로를 주지 않으면 호출 때마다 환경변수로 다시 정한다 (모듈 전역 `NEWS` 가 import 때 경로를 굳히지 않게).
    """

    def __init__(self, path: Optional[Path] = None, override: Optional[Path] = None,
                 now: Callable[[], datetime] = datetime.now) -> None:
        """빈 저장소 (파일은 view·poll 때 읽는다).

        Args:
            path: 스탠스 파일 (None 이면 `stance_path()`).
            override: 끄기 상태 파일 (None 이면 `override_path()`).
            now: 지금 시각을 돌려주는 함수 (시간대 없는 값은 서울 현지 시각으로 본다).
        """
        self._path = Path(path) if path else None
        self._override = Path(override) if override else None
        self._now = now
        self._lock = threading.Lock()
        self._cache: Optional[Tuple[Tuple[str, int, int], Stance]] = None  # ((경로, mtime_ns, 크기), 검증된 스탠스)
        self._last_key: Optional[Tuple[str, Optional[datetime]]] = None  # 직전 poll 의 (상태, 작성 시각)
        self._override_warned: Optional[str] = None  # 마지막으로 경고한 끄기 파일 오류 (같은 오류는 한 번만)

    # -- 시각 ---------------------------------------------------------------

    def _now_seoul(self) -> datetime:
        """지금 시각 (서울). 시간대 없는 값은 서울 현지 시각으로 본다."""
        t = self._now()
        return (t.replace(tzinfo=SEOUL) if t.tzinfo is None else t).astimezone(SEOUL)

    def _today(self) -> date:
        """오늘 날짜 (서울)."""
        return self._now_seoul().date()

    # -- 끄기 상태 ------------------------------------------------------------

    def override_today(self) -> bool:
        """오늘 이 계좌의 뉴스 스탠스를 끄도록 했는가.

        끄기 상태는 `{day, disabled, at}` 파일이고 날짜가 오늘이 아니면 지난 것이다(다음 날 자동 해제).
        파일이 없으면 False, 깨졌거나 형식이 틀리면 끄지 않은 것으로 보고(False) 경고를 남긴다 (같은 오류는 한 번만).

        Returns:
            오늘 끈 상태면 True.
        """
        path = self._override or override_path()
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if not (isinstance(data, dict) and isinstance(data.get("day"), str)
                    and isinstance(data.get("disabled"), bool)):
                raise ValueError("day(문자열)·disabled(true/false) 가 있는 객체가 아닙니다")
        except FileNotFoundError:
            return False
        except (OSError, ValueError) as e:
            message = f"{path} - {e}"
            if message != self._override_warned:
                self._override_warned = message
                logger.warning("뉴스 스탠스 끄기 상태 파일을 읽지 못해 끄지 않은 것으로 봅니다: %s", message)
            return False
        self._override_warned = None
        return bool(data["day"] == self._today().isoformat() and data["disabled"])

    def set_override(self, disabled: bool) -> None:
        """오늘 끄기(True) / 다시 켜기(False)를 원자 저장한다.

        Args:
            disabled: 오늘 이 계좌에서 뉴스 스탠스를 끌지.

        Raises:
            OSError: 저장하지 못했을 때 (이전 파일은 그대로 - 끄기가 조용히 실패하지 않게 호출부가 알려야 한다).
        """
        now = self._now_seoul()
        data = {"day": now.date().isoformat(), "disabled": bool(disabled), "at": now.isoformat(timespec="seconds")}
        with self._lock:
            _atomic_write_text(self._override or override_path(), json.dumps(data, ensure_ascii=False, indent=1) + "\n")

    # -- 읽기 ---------------------------------------------------------------

    def view(self, enabled: bool) -> StanceView:
        """지금 스탠스의 상태와 요인 세기. 어떤 오류도 올리지 않는다 (오류 = invalid, 중립).

        상태 순서: 설정이 꺼짐 → disabled, 오늘 끔 → disabled_today, 파일 없음 → none, 읽기·검증 실패 → invalid(사유),
        작성 후 평일 5일 넘게 지남 → stale, 그 밖 → active. 파일은 (mtime, 크기)가 바뀔 때만 다시 해석하고,
        세기는 감쇠 때문에 오늘 날짜로 매번 계산한다.

        꺼진 상태(disabled·disabled_today)에서도 파일을 같은 캐시로 읽어, 정상이고 오래되지 않았으면 stance·alloc 을
        채운다 (화면이 끈 동안에도 오늘의 스탠스를 보여 주려고 - status 가 active 가 아니니 적용은 되지 않는다).
        파일이 없거나 틀렸거나 오래됐으면 stance 는 None, 세기는 비고 문제는 reason 에 적는다.

        Args:
            enabled: 이 계좌의 설정 `news_enabled`.

        Returns:
            상태 보기. active 가 아니면 호출부는 중립으로 동작한다 (적용하지 않는다).
        """
        if not enabled:
            off: Optional[str] = DISABLED
        else:
            off = DISABLED_TODAY if self.override_today() else None
        with self._lock:
            try:
                inner = self._view_locked()
            except Exception as e:  # 파일·해석·세기 계산 어디서 무엇이 나도 봇이 죽지 않게 (예: 터무니없는 연도의 OverflowError)
                inner = StanceView(INVALID, reason=_failure_reason(e))
        return inner if off is None else self._while_off(off, inner)

    @staticmethod
    def _while_off(status: str, inner: StanceView) -> StanceView:
        """꺼진 상태(disabled·disabled_today)의 보기 - 파일이 정상이면 내용을 싣고, 아니면 문제를 reason 에 적는다.

        Args:
            status: 꺼진 상태 (disabled 또는 disabled_today).
            inner: 파일만 보고 만든 보기 (active·stale·none·invalid).

        Returns:
            status 를 유지한 보기.
        """
        if inner.status == ACTIVE:
            return StanceView(status, stance=inner.stance, alloc=inner.alloc)
        return StanceView(status, reason=_OFF_PROBLEM[inner.status] + inner.reason)

    def _view_locked(self) -> StanceView:
        """파일을 (필요하면) 읽어 상태를 만든다 (잠금은 호출부가 쥔다). 읽기·해석·검증 실패는 예외로 올린다."""
        path = self._path or stance_path()
        try:
            st = path.stat()
        except FileNotFoundError:
            self._cache = None
            return StanceView(NONE)
        key = (str(path), st.st_mtime_ns, st.st_size)
        now = self._now_seoul()
        if self._cache is not None and self._cache[0] == key:
            stance = self._cache[1]
        else:
            self._cache = None  # 실패하면 캐시를 비워 둔다 (옛 정상 값을 붙들지 않고 다음 확인에서 다시 읽음)
            stance = parse_stance(json.loads(path.read_text(encoding="utf-8-sig")), now)
            self._cache = (key, stance)
        today = now.date()
        if is_stale(stance, today):
            return StanceView(
                STALE, reason=f"평일 {STALE_WEEKDAYS}일 넘게 갱신 없음 (작성 {stance.created_at:%Y-%m-%d})", stance=stance)
        return StanceView(ACTIVE, stance=stance, alloc=factor_intensities(stance, today))

    # -- 상태 바뀜 이벤트 -------------------------------------------------------

    def poll(self, enabled: bool) -> StanceView:
        """`view` + 상태가 바뀌었으면(직전 poll 과 (상태, 작성 시각)이 다르면) 이벤트를 한 번 낸다.

        같은 상태를 계속 보면 이벤트가 없다. 처음부터 파일이 없는 것(none)과 설정 꺼짐(disabled)은 이벤트가 없고,
        파일을 본 적이 있다가 none 이 되면(파일 삭제) 알린다. 오늘 끔(disabled_today)은 끄는 순간 한 번만 알린다
        (꺼진 동안 새 스탠스가 와도 다시 알리지 않는다). active 이벤트만 외부 알림(`notify=True`)도 보낸다.

        Args:
            enabled: 이 계좌의 설정 `news_enabled`.

        Returns:
            `view` 결과.
        """
        view = self.view(enabled)
        key = (view.status, view.stance.created_at if view.stance is not None else None)
        with self._lock:
            prev, self._last_key = self._last_key, key
        if key != prev:  # 이벤트는 잠금 밖에서 (BOT_STATE 가 자기 잠금·파일 I/O 를 쓴다)
            self._announce(prev, view)
        return view

    @staticmethod
    def _announce(prev: Optional[Tuple[str, Optional[datetime]]], view: StanceView) -> None:
        """상태가 바뀐 `view` 를 이벤트(kind=system)로 남긴다 (poll 이 바뀜을 확인한 뒤 부른다).

        Args:
            prev: 직전 poll 의 (상태, 작성 시각) - 처음이면 None.
            view: 이번 읽기 결과.
        """
        status = view.status
        if status == ACTIVE:
            stance = view.stance
            assert stance is not None  # active 는 늘 스탠스가 있다
            who = "예약" if stance.source == "scheduled" else "직접"
            # 작성 시각을 붙인다 - 세션 시작 때 지난 거래일 스탠스도 '갱신'으로 알려져 오늘 것처럼 보였다 (12/1)
            BOT_STATE.add_event(
                "system", f"뉴스 스탠스 갱신 ({who}, {stance.created_at:%m/%d %H:%M} 작성, 사건 {len(stance.events)}건): "
                          f"{format_intensities(view.alloc)}",
                notify=True)
        elif status == INVALID:
            logger.warning("뉴스 스탠스 형식 오류 - 중립으로 동작: %s", view.reason)
            BOT_STATE.add_event("system", f"뉴스 스탠스 형식 오류 - 중립으로 동작: {view.reason}")
        elif status == STALE:
            BOT_STATE.add_event("system", f"뉴스 스탠스가 오래됨 (평일 {STALE_WEEKDAYS}일 넘게 갱신 없음) - 중립으로 동작")
        elif status == DISABLED_TODAY and (prev is None or prev[0] != DISABLED_TODAY):
            BOT_STATE.add_event("system", "뉴스 스탠스 오늘 끔")
        elif status == NONE and prev is not None and prev[0] in _SEEN_FILE:
            BOT_STATE.add_event("system", "뉴스 스탠스 파일 없음 - 중립으로 동작")


# 모듈 전역 - 경로는 view·override 때마다 stance_path()·override_path() 로 늦게 정한다
NEWS = NewsStanceStore()


# ---- 원자 저장 ------------------------------------------------------------------------------------


def _replace_with_retry(tmp: Path, path: Path) -> None:
    """tmp 를 path 로 바꿔 놓는다. PermissionError(Windows 에서 읽는 쪽이 파일을 열고 있음)면 0.2초 간격으로 총 5번.

    Args:
        tmp: 다 쓴 임시 파일.
        path: 바꿔 놓을 파일.

    Raises:
        PermissionError: 5번 모두 막혔을 때.
        OSError: 그 밖의 이름 바꾸기 실패 (재시도 없이).
    """
    attempt = 1
    while True:
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt >= _REPLACE_ATTEMPTS:
                raise
            attempt += 1
            _sleep(_REPLACE_WAIT_SEC)


def _atomic_write_text(path: Path, text: str) -> None:
    """임시 파일에 다 쓴 뒤 이름을 바꿔 저장한다 (UTF-8, BOM 없음, 줄바꿈 변환 없음). 실패하면 임시 파일을 지우고 예전 파일을 둔다.

    Args:
        path: 저장할 파일 (폴더는 만든다).
        text: 내용.

    Raises:
        OSError: 쓰기·이름 바꾸기 실패.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")  # 동시에 쓰는 쪽과 겹치지 않게
    try:
        tmp.write_bytes(text.encode("utf-8"))
        _replace_with_retry(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def write_stance(raw: Mapping[str, Any], *, now: Optional[datetime] = None, path: Optional[Path] = None,
                 log_dir: Optional[Path] = None) -> Stance:
    """스탠스 초안을 검증해 원자 저장하고 이력에 한 줄 남긴다 (봇과 같은 검증 코드).

    검증을 통과한 스탠스를 JSON(들여쓰기, UTF-8)으로 임시 파일에 쓰고 이름을 바꿔 저장한 뒤,
    `news_log_dir()/stance-<저장 날짜(서울)>.jsonl` 에 `{"saved_at", "stance"}` 한 줄을 붙인다.
    이력 기록이 실패해도 스탠스는 이미 저장·적용됐으므로 오류 로그만 남긴다.

    Args:
        raw: 스탠스 초안 (`json.loads` 결과).
        now: 저장 시각 (None 이면 지금; 시간대 없는 값은 서울 현지 시각). created_at 이 미래인지 보는 기준이기도 하다.
        path: 저장할 파일 (None 이면 `stance_path()`).
        log_dir: 이력 폴더 (None 이면 `news_log_dir()`).

    Returns:
        검증된 `Stance`.

    Raises:
        StanceError: 검증 실패 - 아무것도 쓰지 않는다.
        OSError: 저장 실패 (임시 파일은 지우고 예전 스탠스 파일은 그대로 둔다).
    """
    t = datetime.now(SEOUL) if now is None else now
    saved = (t.replace(tzinfo=SEOUL) if t.tzinfo is None else t).astimezone(SEOUL)
    stance = parse_stance(raw, saved)
    data = stance.model_dump(mode="json")
    _atomic_write_text(Path(path) if path else stance_path(), json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    history = (Path(log_dir) if log_dir else news_log_dir()) / f"stance-{saved:%Y-%m-%d}.jsonl"
    line = json.dumps({"saved_at": saved.isoformat(timespec="seconds"), "stance": data}, ensure_ascii=False)
    try:
        history.parent.mkdir(parents=True, exist_ok=True)
        with open(history, "a", encoding="utf-8", newline="\n") as f:
            f.write(line + "\n")
    except OSError as e:
        logger.error("뉴스 스탠스 이력 기록 실패 (%s): %s - 스탠스는 저장됐습니다", history, e)
    return stance
