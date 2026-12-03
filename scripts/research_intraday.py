"""
초단타 마지막 시험 - §2-5 장중 신호 후보 50조합의 1년 1분봉 사전 등록 재검증 (오프라인, KIS 호출 없음)

    python scripts/research_intraday.py --sample E      # 탐색 구간 2026-08-31~09-29 (참고, 판정에 안 씀)
    python scripts/research_intraday.py --sample C      # 판정 실행 (스펙·이 스크립트가 커밋된 상태에서만, 한 번)
    python scripts/research_intraday.py --sample C --rerun "<버그 설명>"   # 다시 돌리기 (스펙 §7-6-4, 최대 2번)
    python scripts/research_intraday.py --spreads       # 비용 표를 틱의 호가로 다시 계산 (분봉은 열지 않음)

규칙은 docs/superpowers/specs/2026-11-14-scalp-final-test-design.md 가 정한다 - 문장과 코드가 다르면 문장이 이긴다.
결과는 표준 출력(하네스 → 조합 표 → `VERDICT` 줄, E 는 `REFERENCE` 줄)과 logs/research/scalp-final-test-<표본>-<시각>.json.
실행마다 logs/research/scalp-final-test-runs.jsonl 에 시작·결과 줄을 남긴다 - C 표본의 수익을 계산하는 실행은 옵션과
무관하게 모두 판정 실행으로 센다.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import platform
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from scripts.research_horizon import FEE_ROUND_TRIP_PCT, t_stat  # noqa: E402
from scripts.scalp_backtest import _BAR_FILE_RE, CLOSE_HHMMSS  # noqa: E402
from strategy_builder.core.ticks import etf_tick_size  # noqa: E402
from strategy_builder.runtime.log_analysis import parse_jsonl_line  # noqa: E402
from strategy_builder.runtime.logfiles import jsonl_files, open_text  # noqa: E402

SPEC_PATH = ROOT / "docs" / "superpowers" / "specs" / "2026-11-14-scalp-final-test-design.md"
SCRIPT_PATH = Path(__file__).resolve()
# C 실행 전에 커밋돼 있어야 하는 파일 = 판정 계산에 쓰는 파일 (다른 파일의 작업 트리 변경은 보지 않는다 - 스펙 §7-6-3)
GUARDED_PATHS = (SPEC_PATH, SCRIPT_PATH, ROOT / "tests" / "test_research_intraday.py",
                 ROOT / "scripts" / "research_horizon.py", ROOT / "scripts" / "scalp_backtest.py",
                 ROOT / "strategy_builder" / "core" / "ticks.py", ROOT / "strategy_builder" / "runtime" / "logfiles.py",
                 ROOT / "strategy_builder" / "runtime" / "log_analysis.py")
RUNS_LOG = ROOT / "logs" / "research" / "scalp-final-test-runs.jsonl"  # 실행 기록 (--out-dir 와 무관하게 한 곳)
MAX_RERUNS = 2  # C 다시 돌리기 최대 횟수 (첫 실행 포함 3번)

CODES = ("069500", "091160", "229200", "305720", "449450", "487240", "494670")  # 실전 관심종목 7개 (인버스 제외)
REF_CODE = "069500"  # 늦게 연 날 판단 기준
E_START, E_END = "20260831", "20260929"  # 탐색 구간 (§2-5 가 본 20일) - 판정에 안 씀

STRESS_SLIP_PCT = 0.02  # 스트레스 비용의 미끄러짐 (왕복 %)
OPEN_FIRST_MIN, OPEN_FIRST_MULT = 5, 2.0  # 09:00~09:04 분은 표의 개장 값 2배 (LP 호가 의무 전, 틱이 거의 없음)
SPREAD_FROM, SPREAD_TO = "2026-09-28", "2026-11-13"  # --spreads 가 읽는 틱 파일 날짜 (29개)
# 종목 → (개장 09:00~09:29, 그 밖 09:30~15:19) 호가 스프레드 중앙값(%), 0.001% 단위 올림 - 스펙 §3 표 (판정 뒤 바꾸지 않음)
SPREAD_TABLE: Dict[str, Tuple[float, float]] = {
    "069500": (0.016, 0.012), "091160": (0.043, 0.042), "229200": (0.041, 0.041), "305720": (0.076, 0.074),
    "449450": (0.134, 0.091), "487240": (0.063, 0.057), "494670": (0.148, 0.102),
}

GRID_N = 380  # 09:00~15:19 분 격자
OPEN_SEG_END = 30  # 0~29분 = 개장 시간대
EOD_MIN = 375  # 15:15 - 'EOD' 청산 분
GAP_ENTRY = 1  # 09:01 - 봇 세션이 여는 분
ORB_LAST_SIGNAL = 149  # 11:29
DROP_FIRST, DROP_LAST, DROP_LOOKBACK = 10, 300, 10  # 09:10~14:00, 10분 전 종가 대비
EPS = 1e-12  # 문턱 경계 포함 비교의 부동소수 여유 (비율)

VALID_FIRST_MAX = "090200"  # 첫 봉이 이보다 늦으면 무효
VALID_LATE_BAR = "151500"  # 이 라벨 이상 봉이 하나는 있어야 함
VALID_MIN_BARS = 190  # 09:00~15:19 실제 봉 수 하한
VALID_MAX_JUMP = 0.10  # 이웃 실제 봉 종가 변화 상한 (비율)
GAP_SKIP_AFTER_OPEN = "093000"  # 기준 종목 첫 봉이 이 시각 이후인 날의 다음 거래일은 GAP 제외
NO_TRADE_FROM, NO_TRADE_TO = "152000", "152959"  # 종가 단일가 접수 - 라벨이 분의 시작이면 정상일엔 봉이 없다
NORMAL_DAY_BARS = 381  # 09:00~15:19 380봉 + 15:30 단일가 1봉

MIN_SIGNAL_DAYS = 30  # P1
P_ADJ_MAX = 0.05  # P2
MIN_EFFECT_PCT = 0.05  # P3 (일 평균 순수익 %)
BASELINE_T = 1.65  # P5
BOOT_B, BOOT_CHUNK, BOOT_SEED, BOOT_MIN_N = 10_000, 500, 20261114, 10  # 최대 t 부트스트랩

HOLD_RANK = {15: 0, 30: 1, 60: 2, None: 3}  # 통과가 여럿일 때 보유 짧은 쪽 먼저


# -- 조합 ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Config:
    """신호 조합 하나 (스펙 §1-2).

    Attributes:
        id: 조합 ID (예: ORB15-H30, GAPDN-0.5-H15, MORNUP-1000-1.0-HEOD, DROP-0.5-H60).
        family: ORB·GAP·MORN·DROP.
        hold: 보유 분 (None = EOD 15:15 청산).
        w: ORB 개장 범위 분.
        direction: +1 추종·지속 / -1 반등 (GAP·MORN).
        x: 문턱(%) (GAP·MORN·DROP).
        t0: MORN 진입 분 (60 = 10:00, 120 = 11:00).
    """

    id: str
    family: str
    hold: Optional[int]
    w: int = 0
    direction: int = 0
    x: float = 0.0
    t0: int = 0


def _hold_tag(hold: Optional[int]) -> str:
    """보유 분 → ID 꼬리 ('H30' / 'HEOD')."""
    return "HEOD" if hold is None else f"H{hold}"


def build_configs() -> Tuple[Config, ...]:
    """50조합 (ORB 8 · GAP 12 · MORN 24 · DROP 6, GAP × EOD 없음).

    Returns:
        조합 목록 (가족·파라미터 순).
    """
    out: List[Config] = []
    for w in (15, 30):
        for h in (15, 30, 60, None):
            out.append(Config(f"ORB{w}-{_hold_tag(h)}", "ORB", h, w=w))
    for d, tag in ((+1, "UP"), (-1, "DN")):
        for x in (0.5, 1.0):
            for h in (15, 30, 60):
                out.append(Config(f"GAP{tag}-{x:.1f}-{_hold_tag(h)}", "GAP", h, direction=d, x=x))
    for d, tag in ((+1, "UP"), (-1, "DN")):
        for t0, t0_tag in ((60, "1000"), (120, "1100")):
            for x in (0.5, 1.0):
                for h in (30, 60, None):
                    out.append(Config(f"MORN{tag}-{t0_tag}-{x:.1f}-{_hold_tag(h)}", "MORN", h, direction=d, x=x, t0=t0))
    for x in (0.5, 1.0):
        for h in (15, 30, 60):
            out.append(Config(f"DROP-{x:.1f}-{_hold_tag(h)}", "DROP", h, x=x))
    return tuple(out)


CONFIGS = build_configs()


# -- 격자·유효성 --------------------------------------------------------------------


def minute_index(label: str) -> int:
    """HHMMSS 라벨 → 격자 분 번호 (090000 = 0, 151900 = 379).

    Args:
        label: 6자리 라벨 (앞 4자리만 씀).

    Returns:
        09:00 부터 센 분 (범위 밖이면 음수이거나 380 이상).
    """
    s = str(label).zfill(6)
    return (int(s[:2]) - 9) * 60 + int(s[2:4])


def _prepared(df: pd.DataFrame) -> pd.DataFrame:
    """라벨을 6자리 글자로 맞추고 라벨 순으로 정렬한 사본."""
    out = df.copy()
    out["t"] = out["t"].astype(str).str.zfill(6)
    return out.sort_values("t", kind="stable").reset_index(drop=True)


def _in_range(df: pd.DataFrame) -> pd.DataFrame:
    """09:00~15:19 봉만 (같은 분이 여럿이면 마지막)."""
    m = df["t"].map(minute_index)
    sel = df[(m >= 0) & (m < GRID_N)].copy()
    sel["m"] = m[sel.index]
    return sel.drop_duplicates("m", keep="last")


def minute_grid(df: pd.DataFrame) -> Optional[np.ndarray]:
    """1분봉 표 → 380칸 (O, H, L, C) 격자 (스펙 §1-1).

    거래 없는 분은 직전 봉 종가로 채우고(O=H=L=C), 첫 봉 앞 칸은 첫 봉 시가로 채운다.

    Args:
        df: 열 t·open·high·low·close 를 가진 1분봉 표.

    Returns:
        (380, 4) 배열, 09:00~15:19 에 봉이 없으면 None.
    """
    if df.empty:
        return None
    sel = _in_range(_prepared(df))
    if sel.empty:
        return None
    grid = np.full((GRID_N, 4), np.nan)
    grid[sel["m"].to_numpy()] = sel[["open", "high", "low", "close"]].to_numpy(dtype=float)
    first = int(sel["m"].iloc[0])
    grid[:first] = float(sel["open"].iloc[0])
    last_close = float(sel["close"].iloc[0])
    for m in range(first, GRID_N):
        if np.isnan(grid[m, 0]):
            grid[m] = last_close
        else:
            last_close = grid[m, 3]
    return grid


def day_check(df: pd.DataFrame) -> Tuple[Optional[str], Optional[str]]:
    """(종목, 날) 하루가 무효인 사유와 위치 - 스펙 §2. OHLC·|r| 는 09:00~15:19 실제 봉만 본다.

    Args:
        df: 그 날의 1분봉 표.

    Returns:
        (사유 '봉 없음' | '늦은 첫 봉' | '일찍 끝남' | '봉 부족' | '가격 0 이하' | '1분 변화 10% 초과' | None,
        1분 변화 10% 초과면 처음 넘은 봉의 라벨 | None).
    """
    if df.empty:
        return "봉 없음", None
    p = _prepared(df)
    if p["t"].iloc[0] > VALID_FIRST_MAX:
        return "늦은 첫 봉", None
    if not (p["t"] >= VALID_LATE_BAR).any():
        return "일찍 끝남", None
    sel = _in_range(p)
    if len(sel) < VALID_MIN_BARS:
        return "봉 부족", None
    if (sel[["open", "high", "low", "close"]].to_numpy(dtype=float) <= 0).any():
        return "가격 0 이하", None
    closes = sel["close"].to_numpy(dtype=float)
    jumps = np.nonzero(np.abs(closes[1:] / closes[:-1] - 1) > VALID_MAX_JUMP)[0]
    if len(jumps):
        return "1분 변화 10% 초과", str(sel["t"].iloc[int(jumps[0]) + 1])
    return None, None


def day_invalid(df: pd.DataFrame) -> Optional[str]:
    """(종목, 날) 하루가 무효인 사유 (유효면 None) - `day_check` 의 사유만.

    Args:
        df: 그 날의 1분봉 표.

    Returns:
        무효 사유 또는 None.
    """
    return day_check(df)[0]


def bar_close(df: pd.DataFrame) -> Optional[float]:
    """정규장 종가 - 라벨 ≤ 153000 이고 종가 > 0 인 마지막 봉 (`scalp_backtest._bars_close` 와 같은 규칙).

    Args:
        df: 1분봉 표.

    Returns:
        종가, 없으면 None.
    """
    if df.empty:
        return None
    p = _prepared(df)
    p = p[(p["t"] <= CLOSE_HHMMSS) & (p["close"] > 0)]
    return float(p["close"].iloc[-1]) if not p.empty else None


# -- 자료 -----------------------------------------------------------------------------


@dataclass
class DayBars:
    """(종목, 날) 하루 자료.

    Attributes:
        grid: 380칸 격자 (무효면 None 일 수 있음).
        first: 첫 봉 라벨.
        close: 정규장 종가 (다음 날 GAP 의 PC 후보).
        invalid: 무효 사유 (유효면 None).
        open_bar: 09:00 분(라벨 0900xx) 실제 봉이 있는지 - 없으면 그 (종목, 날)의 GAP 은 없다 (스펙 §1-2).
        jump_at: '1분 변화 10% 초과' 면 그 봉의 라벨.
        n_bars: 파일의 봉 수 (라벨 규약 확인용).
        no_trade_bars: 라벨 152000~152959 봉 수 (라벨 규약 확인용).
    """

    grid: Optional[np.ndarray]
    first: str
    close: Optional[float]
    invalid: Optional[str]
    open_bar: bool = True
    jump_at: Optional[str] = None
    n_bars: int = 0
    no_trade_bars: int = 0


@dataclass
class BarsData:
    """분봉 폴더 전체 (한 번 읽어 여러 조합이 쓴다).

    Attributes:
        codes: 읽은 종목.
        calendar: 거래일 달력 - 폴더의 모든 분봉 파일 날짜의 합집합 (YYYYMMDD, 오름차순).
        days: (종목, 날) → 하루 자료.
        gap_skip: GAP 에서 뺄 날 (기준 종목이 09:30 넘어 연 날의 다음 거래일).
        files: 폴더의 분봉 파일 수.
    """

    codes: Tuple[str, ...]
    calendar: List[str]
    days: Dict[Tuple[str, str], DayBars]
    gap_skip: Set[str] = field(default_factory=set)
    files: int = 0
    _opens: Dict[Tuple[str, Tuple[str, ...]], Tuple[Dict[str, int], np.ndarray]] = field(default_factory=dict, repr=False)

    def prev_close(self, code: str, day: str) -> Optional[float]:
        """그 종목의 바로 앞 거래일 정규장 종가 (앞날 파일이 없거나 무효면 None).

        Args:
            code: 종목.
            day: 날짜.

        Returns:
            PC, 없으면 None.
        """
        i = self.calendar.index(day)
        if i == 0:
            return None
        prev = self.days.get((code, self.calendar[i - 1]))
        if prev is None or prev.invalid:
            return None
        return prev.close

    def open_matrix(self, code: str, days: Sequence[str]) -> Tuple[Dict[str, int], np.ndarray]:
        """그 종목의 유효일 시가 격자 (기준선용, 표본마다 한 번 만들어 둔다).

        Args:
            code: 종목.
            days: 표본 날.

        Returns:
            (날 → 행 번호, (유효일 수, 380) 시가 배열).
        """
        key = (code, tuple(days))
        if key not in self._opens:
            rows = [(d, self.days[(code, d)].grid) for d in days
                    if (code, d) in self.days and not self.days[(code, d)].invalid]
            index = {d: i for i, (d, _) in enumerate(rows)}
            mat = np.array([g[:, 0] for _, g in rows]) if rows else np.empty((0, GRID_N))
            self._opens[key] = (index, mat)
        return self._opens[key]


def load_bars(bars_dir: Path, codes: Sequence[str] = CODES) -> BarsData:
    """분봉 폴더를 읽는다 (달력은 폴더의 모든 파일 날짜, 자료는 codes 만).

    Args:
        bars_dir: <코드>-<YYYYMMDD>.csv 폴더.
        codes: 읽을 종목.

    Returns:
        BarsData (늦게 연 날 표시·GAP 제외 날 포함).
    """
    files = sorted(Path(bars_dir).glob("*.csv")) if Path(bars_dir).is_dir() else []
    cal: Set[str] = set()
    days: Dict[Tuple[str, str], DayBars] = {}
    n_files = 0
    for path in files:
        m = _BAR_FILE_RE.match(path.name)
        if not m:
            continue
        n_files += 1
        cal.add(m.group("day"))
        if m.group("code") not in codes:
            continue
        df = pd.read_csv(path, dtype={"t": str})
        labels = _prepared(df)["t"] if not df.empty else pd.Series([], dtype=str)
        reason, jump_at = day_check(df)
        days[(m.group("code"), m.group("day"))] = DayBars(
            minute_grid(df), str(labels.iloc[0]) if len(labels) else "", bar_close(df), reason,
            open_bar=bool((labels.str[:4] == "0900").any()), jump_at=jump_at, n_bars=len(labels),
            no_trade_bars=int(((labels >= NO_TRADE_FROM) & (labels <= NO_TRADE_TO)).sum()))
    calendar = sorted(cal)
    gap_skip: Set[str] = set()
    for i, day in enumerate(calendar):
        ref = days.get((REF_CODE, day))
        if ref is None:
            continue
        if ref.first > VALID_FIRST_MAX:
            for code in codes:
                db = days.get((code, day))
                if db is not None and not db.invalid:
                    db.invalid = "늦게 연 날"
        if ref.first >= GAP_SKIP_AFTER_OPEN and i + 1 < len(calendar):
            gap_skip.add(calendar[i + 1])
    return BarsData(tuple(codes), calendar, days, gap_skip, n_files)


def sample_days(data: BarsData, sample: str) -> List[str]:
    """표본 날 - E = 탐색 구간, C = 그 밖. 유효한 (종목, 날)이 하나라도 있는 날만.

    Args:
        data: 분봉 자료.
        sample: "C" 또는 "E".

    Returns:
        날짜 목록 (오름차순).
    """
    def in_e(d: str) -> bool:
        """탐색 구간 안인지."""
        return E_START <= d <= E_END

    out = []
    for d in data.calendar:
        if in_e(d) != (sample == "E"):
            continue
        if any((c, d) in data.days and not data.days[(c, d)].invalid for c in data.codes):
            out.append(d)
    return out


# -- 신호 -----------------------------------------------------------------------------


def orb_signal(grid: np.ndarray, w: int) -> Optional[int]:
    """개장범위 돌파: 09:00~(09:00+w-1) 고가 최댓값을 [09:00+w, 11:29] 종가가 처음 '넘은' 봉의 다음 분.

    Args:
        grid: 380칸 격자.
        w: 범위 분.

    Returns:
        진입 분, 없으면 None.
    """
    orh = grid[:w, 1].max()
    hit = np.nonzero(grid[w:ORB_LAST_SIGNAL + 1, 3] > orh)[0]
    return int(w + hit[0] + 1) if len(hit) else None


def gap_signal(grid: np.ndarray, pc: Optional[float], direction: int, x: float) -> Optional[int]:
    """갭: g = O[09:00] / PC − 1 이 추종 ≥ +x% / 반등 ≤ −x% 면 09:01 진입.

    Args:
        grid: 380칸 격자.
        pc: 전일 종가 (None 이면 신호 없음).
        direction: +1 추종 / -1 반등.
        x: 문턱(%).

    Returns:
        진입 분(1), 없으면 None.
    """
    if not pc:
        return None
    g = grid[0, 0] / pc - 1
    hit = g >= x / 100 - EPS if direction > 0 else g <= -x / 100 + EPS
    return GAP_ENTRY if hit else None


def morn_signal(grid: np.ndarray, t0: int, direction: int, x: float) -> Optional[int]:
    """오전 추세: m = C[T0−1] / O[09:00] − 1 이 지속 ≥ +x% / 반등 ≤ −x% 면 T0 진입.

    Args:
        grid: 380칸 격자.
        t0: 진입 분 (60 = 10:00, 120 = 11:00).
        direction: +1 지속 / -1 반등.
        x: 문턱(%).

    Returns:
        진입 분(t0), 없으면 None.
    """
    m = grid[t0 - 1, 3] / grid[0, 0] - 1
    hit = m >= x / 100 - EPS if direction > 0 else m <= -x / 100 + EPS
    return t0 if hit else None


def drop_signal(grid: np.ndarray, x: float) -> Optional[int]:
    """10분 급락 반등: s ∈ [09:10, 14:00] 중 C[s] / C[s−10] − 1 ≤ −x% 인 첫 봉의 다음 분.

    Args:
        grid: 380칸 격자.
        x: 문턱(%).

    Returns:
        진입 분, 없으면 None.
    """
    c = grid[:, 3]
    r = c[DROP_FIRST:DROP_LAST + 1] / c[DROP_FIRST - DROP_LOOKBACK:DROP_LAST + 1 - DROP_LOOKBACK] - 1
    hit = np.nonzero(r <= -x / 100 + EPS)[0]
    return int(DROP_FIRST + hit[0] + 1) if len(hit) else None


def entry_minute(cfg: Config, grid: np.ndarray, pc: Optional[float]) -> Optional[int]:
    """조합의 진입 분 (신호 없으면 None).

    Args:
        cfg: 조합.
        grid: 380칸 격자.
        pc: 전일 종가 (GAP 만 씀).

    Returns:
        진입 분 또는 None.
    """
    if cfg.family == "ORB":
        return orb_signal(grid, cfg.w)
    if cfg.family == "GAP":
        return gap_signal(grid, pc, cfg.direction, cfg.x)
    if cfg.family == "MORN":
        return morn_signal(grid, cfg.t0, cfg.direction, cfg.x)
    return drop_signal(grid, cfg.x)


def exit_minute(cfg: Config, entry: int) -> int:
    """청산 분 = 진입 + 보유, EOD 면 15:15."""
    return EOD_MIN if cfg.hold is None else entry + cfg.hold


def delayed(cfg: Config, entry: int) -> Tuple[int, int]:
    """P6 - 진입·청산을 한 봉씩 늦춘 (진입, 청산) (EOD 청산은 15:15 그대로)."""
    return entry + 1, EOD_MIN if cfg.hold is None else entry + 1 + cfg.hold


# -- 비용 -----------------------------------------------------------------------------


def spread_pct(code: str, minute: int, price: float) -> float:
    """S(분, 가격) = max(비용 표 값, ETF 호가 1칸 ÷ 가격 × 100) (%). 09:00~09:04 분은 표의 개장 값 × 2.

    Args:
        code: 종목.
        minute: 격자 분 (0~4 첫 5분, 0~29 개장, 그 밖).
        price: 그 분 가격.

    Returns:
        스프레드(%).
    """
    table = SPREAD_TABLE[code][0 if minute < OPEN_SEG_END else 1]
    if minute < OPEN_FIRST_MIN:
        table *= OPEN_FIRST_MULT
    return max(table, etf_tick_size(price) / price * 100)


def trade_cost(code: str, entry: int, entry_px: float, exit_: int, exit_px: float, stress: bool = False) -> float:
    """왕복 비용(%) - 기본 0.03 + ½S(진입) + ½S(청산), 스트레스 0.03 + S(진입) + S(청산) + 0.02.

    Args:
        code: 종목.
        entry: 진입 분.
        entry_px: 진입 가격.
        exit_: 청산 분.
        exit_px: 청산 가격.
        stress: 스트레스 비용이면 True.

    Returns:
        비용(%).
    """
    se, sx = spread_pct(code, entry, entry_px), spread_pct(code, exit_, exit_px)
    if stress:
        return FEE_ROUND_TRIP_PCT + se + sx + STRESS_SLIP_PCT
    return FEE_ROUND_TRIP_PCT + se / 2 + sx / 2


# -- 거래 -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Trade:
    """한 (조합, 종목, 날) 거래 - 수익은 모두 %.

    Attributes:
        day: 날짜.
        code: 종목.
        entry: 진입 분.
        exit: 청산 분.
        gross: 총수익.
        net: 기본 비용 뒤 순수익.
        stress: 스트레스 비용 뒤 순수익.
        delay_net: 한 봉 늦춘 거래의 기본 비용 뒤 순수익 (P6).
        excess: 총수익 − 시각 맞춤 기준선 (P5, 기준선을 못 내면 NaN).
    """

    day: str
    code: str
    entry: int
    exit: int
    gross: float
    net: float
    stress: float
    delay_net: float
    excess: float


def _ret(grid: np.ndarray, entry: int, exit_: int) -> float:
    """O[exit] / O[entry] − 1 (%)."""
    return (grid[exit_, 0] / grid[entry, 0] - 1) * 100


def config_trades(cfg: Config, data: BarsData, days: Sequence[str]) -> List[Trade]:
    """표본 날에서 조합의 거래 (종목·날마다 첫 신호 1건).

    Args:
        cfg: 조합.
        data: 분봉 자료.
        days: 표본 날.

    Returns:
        거래 목록 (날·종목 순).
    """
    out: List[Trade] = []
    for day in days:
        for code in data.codes:
            db = data.days.get((code, day))
            if db is None or db.invalid or db.grid is None:
                continue
            pc = None  # GAP 은 09:00 실제 봉이 있고 제외 날이 아닐 때만 (채운 09:00 칸은 09:01 에 아직 없는 가격)
            if cfg.family == "GAP" and day not in data.gap_skip and db.open_bar:
                pc = data.prev_close(code, day)
            e = entry_minute(cfg, db.grid, pc)
            if e is None:
                continue
            g = db.grid
            x = exit_minute(cfg, e)
            gross = _ret(g, e, x)
            e2, x2 = delayed(cfg, e)
            index, mat = data.open_matrix(code, days)
            r = (mat[:, x] / mat[:, e] - 1) * 100
            base = (r.sum() - r[index[day]]) / (len(r) - 1) if len(r) > 1 else math.nan
            out.append(Trade(
                day=day, code=code, entry=e, exit=x, gross=gross,
                net=gross - trade_cost(code, e, g[e, 0], x, g[x, 0]),
                stress=gross - trade_cost(code, e, g[e, 0], x, g[x, 0], stress=True),
                delay_net=_ret(g, e2, x2) - trade_cost(code, e2, g[e2, 0], x2, g[x2, 0]),
                excess=gross - base))
    return out


# -- 통계 -----------------------------------------------------------------------------


def daily_t(daily: pd.Series) -> float:
    """일 값의 t = 평균 ÷ (표준편차(ddof=1) ÷ √N), N < 2 거나 분산 0 이면 0."""
    return float(t_stat(daily.astype(float)))


def daily_values(trades: Sequence[Trade], attr: str = "net", drop_code: Optional[str] = None) -> pd.Series:
    """날마다 그날 거래들의 attr 평균 (거래 없는 날은 없음).

    Args:
        trades: 거래 목록.
        attr: Trade 의 수익 필드 이름.
        drop_code: 이 종목 거래는 빼고 계산 (P9).

    Returns:
        날짜 색인 Series (오름차순, 결측 값은 뺌).
    """
    rows = [(t.day, getattr(t, attr)) for t in trades if t.code != drop_code]
    if not rows:
        return pd.Series(dtype=float)
    s = pd.DataFrame(rows, columns=["day", "v"]).dropna().groupby("day")["v"].mean()
    return s.sort_index()


def resample_t(sample: np.ndarray, means: np.ndarray, min_n: int = BOOT_MIN_N) -> np.ndarray:
    """부트스트랩 추출들의 조합별 t* = (추출 평균 − 원래 평균) ÷ (추출 표준편차 ÷ √추출 N).

    Args:
        sample: (추출 수, 날 수, 조합 수) - 결측은 NaN.
        means: 조합별 원래 평균.
        min_n: 추출 N 이 이보다 작거나 표준편차가 0 이면 -inf (그 추출의 최댓값에서 빠짐).

    Returns:
        (추출 수, 조합 수) t*.
    """
    mask = ~np.isnan(sample)
    n = mask.sum(axis=1)
    vals = np.where(mask, sample, 0.0)
    with np.errstate(divide="ignore", invalid="ignore"):
        mean_b = vals.sum(axis=1) / n
        dev = np.where(mask, sample - mean_b[:, None, :], 0.0)
        sd = np.sqrt((dev ** 2).sum(axis=1) / (n - 1))
        t = (mean_b - means[None, :]) / (sd / np.sqrt(n))
    bad = (n < min_n) | ~(sd > 0)
    t[bad] = -np.inf
    return t


def maxt_pvalues(matrix: np.ndarray, t_obs: np.ndarray, b: int = BOOT_B, seed: int = BOOT_SEED,
                 chunk: int = BOOT_CHUNK, min_n: int = BOOT_MIN_N) -> np.ndarray:
    """최대 t 부트스트랩의 보정 p (한쪽) - 스펙 §5.

    Args:
        matrix: (날 수, 적격 조합 수) 일 값 (결측 NaN).
        t_obs: 조합별 원래 t.
        b: 추출 횟수.
        seed: 난수 씨앗.
        chunk: 한 번에 뽑는 추출 수.
        min_n: 추출 N 하한.

    Returns:
        조합별 p_adj = (1 + #{M_b ≥ t_c}) ÷ (b + 1).
    """
    n_days = matrix.shape[0]
    means = np.nanmean(matrix, axis=0)
    rng = np.random.default_rng(seed)
    maxima = np.empty(b)
    done = 0
    while done < b:
        m = min(chunk, b - done)
        idx = rng.integers(0, n_days, size=(m, n_days))
        maxima[done:done + m] = resample_t(matrix[idx], means, min_n).max(axis=1)
        done += m
    return (1 + (maxima[:, None] >= np.asarray(t_obs)[None, :]).sum(axis=0)) / (b + 1)


def bonferroni_p(t: float, k: int) -> float:
    """참고용 Bonferroni p = k × 한쪽 정규 p (최대 1, k = 0 이면 1)."""
    if k <= 0:
        return 1.0
    return min(1.0, k * 0.5 * math.erfc(t / math.sqrt(2)))


def _mean_pos(s: pd.Series) -> bool:
    """값이 있고 평균 > 0 인지."""
    return bool(len(s) and s.mean() > 0)


def criteria(trades: Sequence[Trade], p_adj: Optional[float], min_days: int = MIN_SIGNAL_DAYS) -> Dict[str, bool]:
    """통과 조건 P1~P9 (스펙 §5, 기본 비용 기준).

    Args:
        trades: 조합의 거래 (C 표본).
        p_adj: 최대 t 부트스트랩 보정 p (적격이 아니면 None).
        min_days: P1 신호일 하한.

    Returns:
        {"P1": bool, …, "P9": bool}.
    """
    net = daily_values(trades)
    out = {"P1": len(net) >= min_days, "P2": p_adj is not None and p_adj < P_ADJ_MAX,
           "P3": bool(len(net) and net.mean() >= MIN_EFFECT_PCT),
           "P4": _mean_pos(daily_values(trades, "stress"))}
    excess = daily_values(trades, "excess")
    out["P5"] = _mean_pos(excess) and daily_t(excess) >= BASELINE_T
    out["P6"] = _mean_pos(daily_values(trades, "delay_net"))
    if len(net):
        months = net.groupby(net.index.str[:6]).sum()
        out["P7"] = _mean_pos(net.drop(net.idxmax())) and _mean_pos(net[net.index.str[:6] != months.idxmax()])
    else:
        out["P7"] = False
    h = len(net) // 2
    out["P8"] = _mean_pos(net.iloc[:h]) and _mean_pos(net.iloc[h:])
    out["P9"] = all(_mean_pos(daily_values(trades, drop_code=c)) for c in CODES)
    return out


def verdict(rows: Sequence[Mapping[str, Any]]) -> Tuple[str, Optional[str]]:
    """판정 - P1~P9 를 모두 넘는 조합이 있으면 PASS 와 선택 조합.

    선택 순서: p_adj 작은 쪽 → t 큰 쪽 → 보유 짧은 쪽(15 < 30 < 60 < EOD) → ID 순.

    Args:
        rows: 조합별 결과 (id·pass·p_adj·t·hold).

    Returns:
        ("PASS", 조합 ID) 또는 ("FAIL", None).
    """
    passed = [r for r in rows if r["pass"]]
    if not passed:
        return "FAIL", None
    best = min(passed, key=lambda r: (r["p_adj"], -r["t"], HOLD_RANK[r["hold"]], r["id"]))
    return "PASS", best["id"]


def build_harness(data: BarsData, sample: str) -> Dict[str, Any]:
    """수익을 계산하기 전에 찍는 하네스 (스펙 §2) - 수익·가격 경로는 보지 않는다.

    Args:
        data: 분봉 자료.
        sample: "C" 또는 "E".

    Returns:
        파일·달력·표본 날 D 수, 종목별 유효일, 무효 (종목, 날) 사유별 목록, GAP 제외(앞날 늦게 연 날·09:00 봉 없음),
        라벨 규약 확인 수 (signal_days 는 evaluate 가 더한다).
    """
    days = sample_days(data, sample)
    day_set = set(days)

    def in_sample(d: str) -> bool:
        """그 날이 이 표본 쪽(E 구간 안/밖)인지 (무효 날은 표본 날 목록에 없을 수 있다)."""
        return (E_START <= d <= E_END) == (sample == "E")

    invalid: Dict[str, List[str]] = {}
    for (code, day), db in sorted(data.days.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        if db.invalid and in_sample(day):
            invalid.setdefault(db.invalid, []).append(f"{code}:{day}" + (f"@{db.jump_at}" if db.jump_at else ""))
    valid = [(c, d) for d in days for c in data.codes if (c, d) in data.days and not data.days[(c, d)].invalid]
    loaded = list(data.days.values())
    return {
        "files": data.files, "calendar_days": len(data.calendar), "days": len(days),
        "first_day": days[0] if days else None, "last_day": days[-1] if days else None,
        "valid_days": {c: sum(1 for cc, _ in valid if cc == c) for c in data.codes},
        "invalid_reasons": {k: len(v) for k, v in sorted(invalid.items())}, "invalid": dict(sorted(invalid.items())),
        "gap_skip": sorted(d for d in data.gap_skip if d in day_set),
        "gap_no_open": [f"{c}:{d}" for c, d in valid if not data.days[(c, d)].open_bar],
        "labels": {"loaded": len(loaded), "no_trade_window": sum(1 for x in loaded if x.no_trade_bars),
                   "normal_bars": sum(1 for x in loaded if x.n_bars == NORMAL_DAY_BARS)},
    }


def evaluate(data: BarsData, sample: str, min_days: int = MIN_SIGNAL_DAYS, b: int = BOOT_B, seed: int = BOOT_SEED,
             chunk: int = BOOT_CHUNK, harness: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """표본 하나의 50조합 평가와 판정 (E 는 판정 없이 'REFERENCE').

    Args:
        data: 분봉 자료.
        sample: "C"(판정) 또는 "E"(참고).
        min_days: P1 하한.
        b: 부트스트랩 추출 횟수.
        seed: 난수 씨앗.
        chunk: 한 번에 뽑는 추출 수.
        harness: 먼저 찍은 하네스 (None 이면 여기서 만든다).

    Returns:
        {"sample", "harness", "configs": [조합별 결과], "verdict", "selected", "boot", "seed", "min_days", "eligible"}.
    """
    days = sample_days(data, sample)
    trades = {cfg.id: config_trades(cfg, data, days) for cfg in CONFIGS}
    nets = {k: daily_values(v) for k, v in trades.items()}
    eligible = [cfg.id for cfg in CONFIGS if len(nets[cfg.id]) >= min_days]
    t_obs = {k: daily_t(v) for k, v in nets.items()}
    p_adj: Dict[str, float] = {}
    if eligible:
        matrix = np.array([[nets[k].get(d, np.nan) for k in eligible] for d in days], dtype=float)
        p = maxt_pvalues(matrix, np.array([t_obs[k] for k in eligible]), b=b, seed=seed, chunk=chunk)
        p_adj = {k: float(v) for k, v in zip(eligible, p, strict=True)}
    rows = []
    for cfg in CONFIGS:
        tr, net = trades[cfg.id], nets[cfg.id]
        crit = criteria(tr, p_adj.get(cfg.id), min_days)
        excess = daily_values(tr, "excess")
        rows.append({
            "id": cfg.id, "family": cfg.family, "hold": cfg.hold, "n_days": int(len(net)), "n_trades": len(tr),
            "mean": float(net.mean()) if len(net) else None, "t": t_obs[cfg.id],
            "p_adj": p_adj.get(cfg.id), "p_bonf": bonferroni_p(t_obs[cfg.id], len(eligible)) if cfg.id in p_adj else None,
            "eligible": cfg.id in p_adj, "criteria": crit, "pass": all(crit.values()),
            "stress_mean": float(daily_values(tr, "stress").mean()) if len(net) else None,
            "delay_mean": float(daily_values(tr, "delay_net").mean()) if len(net) else None,
            "excess_mean": float(excess.mean()) if len(excess) else None, "excess_t": daily_t(excess),
            "gross_mean": float(daily_values(tr, "gross").mean()) if len(net) else None,
        })
    result, selected = verdict(rows) if sample == "C" else ("REFERENCE", None)
    h = dict(harness) if harness is not None else build_harness(data, sample)
    h["signal_days"] = {r["id"]: r["n_days"] for r in rows}
    return {"sample": sample, "harness": h, "configs": rows, "verdict": result, "selected": selected,
            "boot": b, "seed": seed, "min_days": min_days, "eligible": len(eligible)}


# -- 스프레드 표 -----------------------------------------------------------------------


def round_up(v: float) -> float:
    """0.001% 단위 올림."""
    return math.ceil(round(v * 1000, 9)) / 1000


def _upper_median(xs: List[float]) -> float:
    """중앙값 (짝수 개면 위쪽 값), 비면 NaN."""
    if not xs:
        return math.nan
    s = sorted(xs)
    return s[len(s) // 2]


def spread_table(ticks_dir: Path, start: str = SPREAD_FROM,
                 end: str = SPREAD_TO) -> Dict[str, Tuple[float, float, int, int]]:
    """틱 기록의 호가(bid1·ask1)만으로 종목별 시간대 스프레드 중앙값(%) - 스펙 §3.

    가격 경로·수익은 계산하지 않는다. 파일 날짜 start~end, 09:00:00~15:19:59, bid1 > 0, ask1 > bid1 인 틱만 쓴다.

    Args:
        ticks_dir: ticks-날짜.jsonl(.gz) 폴더.
        start: 첫 파일 날짜 (YYYY-MM-DD).
        end: 마지막 파일 날짜 (YYYY-MM-DD).

    Returns:
        종목 → (개장 중앙값, 그 밖 중앙값, 개장 틱 수, 그 밖 틱 수).
    """
    vals: Dict[str, Tuple[List[float], List[float]]] = {}
    for path in jsonl_files(ticks_dir, "ticks"):
        dm = re.search(r"\d{4}-\d{2}-\d{2}", path.name)
        if dm is None or not (start <= dm.group(0) <= end):
            continue
        with open_text(path) as f:
            for line in f:
                rec = parse_jsonl_line(line)
                if rec is None:
                    continue
                bid, ask, ts = rec.get("bid1"), rec.get("ask1"), str(rec.get("ts", ""))
                if not (isinstance(bid, (int, float)) and isinstance(ask, (int, float)) and 0 < bid < ask) or len(ts) < 19:
                    continue
                hms = ts[11:19]
                if not ("09:00:00" <= hms < "15:20:00"):
                    continue
                spr = (ask - bid) / ((ask + bid) / 2) * 100
                pair = vals.setdefault(str(rec.get("code")).zfill(6), ([], []))
                pair[0 if hms < "09:30:00" else 1].append(spr)
    return {c: (_upper_median(o), _upper_median(r), len(o), len(r)) for c, (o, r) in sorted(vals.items())}


# -- 무결성 ---------------------------------------------------------------------------


def file_sha256(path: Path) -> str:
    """파일 SHA-256 (16진수)."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def git_head() -> str:
    """HEAD 커밋 해시 (못 얻으면 'unknown')."""
    try:
        res = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return res.stdout.strip() or "unknown"


def uncommitted(paths: Iterable[Path]) -> List[str]:
    """이 파일들 중 커밋되지 않은 변경 (git status --porcelain 줄, 확인 못 하면 그 사유 한 줄).

    Args:
        paths: 확인할 파일.

    Returns:
        변경 줄 목록 (비면 모두 커밋됨).
    """
    try:
        res = subprocess.run(["git", "status", "--porcelain", "--", *map(str, paths)], cwd=ROOT,
                             capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as e:
        return [f"git 상태를 확인하지 못함: {e}"]
    if res.returncode != 0:
        return [f"git 상태를 확인하지 못함: {res.stderr.strip()}"]
    return [line for line in res.stdout.splitlines() if line.strip()]


# -- 출력 -----------------------------------------------------------------------------


def _fmt(v: Optional[float], spec: str) -> str:
    """None 이면 '-'."""
    return "-" if v is None else format(v, spec)


def render_harness(h: Mapping[str, Any], meta: Mapping[str, Any], sample: str) -> str:
    """하네스를 사람이 읽는 글로 (수익 계산 전에 찍는다).

    Args:
        h: build_harness 결과.
        meta: 실행 정보 (spec_sha256·head·ts·official·버전).
        sample: "C" 또는 "E".

    Returns:
        여러 줄 글.
    """
    lb = h["labels"]
    lines = [
        f"# 초단타 마지막 시험 - 표본 {sample} ({'판정 실행' if meta['official'] else '참고 실행 - 판정에 안 씀'})",
        f"스펙 SHA-256 {meta['spec_sha256']} · HEAD {meta['head']} · {meta['ts']} · python {meta['python']} · "
        f"numpy {meta['numpy']} · pandas {meta['pandas']}" + (f" · 다시 돌리기: {meta['rerun']}" if meta.get("rerun") else ""),
        f"분봉 파일 {h['files']} · 달력 {h['calendar_days']}일 · 표본 날 D {h['days']}일 ({h['first_day']} ~ {h['last_day']})",
        f"라벨 규약: 읽은 (종목, 날) {lb['loaded']} · 15:20~15:29 라벨이 있는 (종목, 날) {lb['no_trade_window']} · "
        f"하루 {NORMAL_DAY_BARS}봉 {lb['normal_bars']}",
        "종목별 유효일: " + ", ".join(f"{c} {n}" for c, n in h["valid_days"].items()),
        "무효 (종목, 날): " + (", ".join(f"{k} {v}" for k, v in h["invalid_reasons"].items()) or "없음"),
    ]
    lines += [f"  - {k}: {', '.join(v)}" for k, v in h["invalid"].items()]
    lines.append(f"GAP 제외: 앞날이 09:30 넘어 연 날 {len(h['gap_skip'])}일 ({', '.join(h['gap_skip']) or '없음'}) · "
                 f"09:00 봉 없는 (종목, 날) {len(h['gap_no_open'])} ({', '.join(h['gap_no_open']) or '없음'})")
    return "\n".join(lines)


def render_results(res: Mapping[str, Any]) -> str:
    """조합 표와 마지막 줄 (C 는 `VERDICT`, E 는 `REFERENCE`).

    Args:
        res: evaluate 결과.

    Returns:
        여러 줄 글.
    """
    lines = [
        f"적격 조합 K (P1, 신호일 ≥ {res['min_days']}) {res['eligible']}개 · 부트스트랩 B={res['boot']:,} 씨앗 {res['seed']}",
        "",
        "| 조합 | 신호일 | 거래 | 일평균 순% | t | p_adj | Bonf p | 스트레스% | 지연% | 초과% (t) | P1~P9 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in res["configs"]:
        marks = "".join("O" if r["criteria"][f"P{i}"] else "x" for i in range(1, 10))
        lines.append(
            f"| {r['id']} | {r['n_days']} | {r['n_trades']} | {_fmt(r['mean'], '+.4f')} | {r['t']:.2f} | "
            f"{_fmt(r['p_adj'], '.4f')} | {_fmt(r['p_bonf'], '.4f')} | {_fmt(r['stress_mean'], '+.4f')} | "
            f"{_fmt(r['delay_mean'], '+.4f')} | {_fmt(r['excess_mean'], '+.4f')} ({r['excess_t']:.2f}) | {marks} |")
    lines.append("")
    if res["sample"] == "C":
        lines.append(f"VERDICT: {res['verdict']}" + (f" {res['selected']}" if res["selected"] else ""))
    else:
        lines.append(f"REFERENCE: 표본 {res['sample']} 참고 실행 - 판정 없음")
    return "\n".join(lines)


def read_runs(path: Path) -> List[Dict[str, Any]]:
    """실행 기록 (파일이 없으면 빈 목록, 못 읽는 줄은 건너뜀).

    Args:
        path: scalp-final-test-runs.jsonl.

    Returns:
        줄마다 dict.
    """
    if not Path(path).exists():
        return []
    with Path(path).open(encoding="utf-8") as f:
        return [r for r in (parse_jsonl_line(x) for x in f) if r is not None]


def append_run(path: Path, rec: Mapping[str, Any]) -> None:
    """실행 기록에 한 줄을 더한다 (폴더가 없으면 만든다).

    Args:
        path: scalp-final-test-runs.jsonl.
        rec: 기록할 값.
    """
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with Path(path).open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(dict(rec), ensure_ascii=False, default=str) + "\n")


def c_run_refusal(rerun: Optional[str], boot: int) -> Optional[str]:
    """C 실행을 거부할 사유 (스펙 §7-6-3·4) - 돌려도 되면 None.

    모든 C 실행이 판정 실행이다: B 는 사전 등록 값만, 판정 계산 파일은 커밋 상태, 실행 기록에 C 시작 줄이 있으면
    `--rerun` 으로만(최대 2번).

    Args:
        rerun: --rerun 의 버그 설명 (없으면 None).
        boot: --boot 값.

    Returns:
        거부 사유 글 또는 None.
    """
    if boot != BOOT_B:
        return f"C 표본은 사전 등록 B={BOOT_B:,} 로만 돈다 - C 실행은 모두 판정 실행이다 (스펙 §7-6-4)"
    dirty = uncommitted(GUARDED_PATHS)
    if dirty:
        return "C 표본은 판정 계산 파일이 커밋된 상태에서만 돈다 (스펙 §7-6-3) - 먼저 커밋하세요:\n  " + "\n  ".join(dirty)
    starts = [r for r in read_runs(RUNS_LOG) if r.get("sample") == "C" and r.get("event") == "start"]
    if starts and not rerun:
        return (f"C 판정 실행이 이미 {len(starts)}번 있다 (첫 실행 {starts[0].get('ts')}) - 다시 돌리기는 "
                '--rerun "<문장과 다르게 구현된 버그>" 로만 (스펙 §7-6-4)')
    if rerun and not starts:
        return "앞선 C 실행이 없어 다시 돌리기가 아니다 - --rerun 없이 돌린다"
    if len(starts) > MAX_RERUNS:
        return f"다시 돌리기는 최대 {MAX_RERUNS}번이다 - 세 번째가 필요하면 미통과 (스펙 §7-6-4)"
    return None


def main(argv: Optional[List[str]] = None) -> int:
    """CLI 진입점.

    Args:
        argv: 인자 (None 이면 sys.argv).

    Returns:
        0 정상, 2 실행 거부(분봉 없음·C 표본 거부 사유).
    """
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sample", choices=("C", "E"), help="C = 판정 표본, E = 탐색 구간(참고)")
    ap.add_argument("--spreads", action="store_true", help="비용 표를 틱의 호가로 다시 계산 (분봉은 열지 않음)")
    ap.add_argument("--bars", default=str(ROOT / "logs" / "real" / "bars"), help="1분봉 폴더")
    ap.add_argument("--ticks-dir", default=str(ROOT / "logs" / "real"), help="틱 폴더 (--spreads)")
    ap.add_argument("--out-dir", default=str(ROOT / "logs" / "research"), help="결과 파일 폴더")
    ap.add_argument("--boot", type=int, default=BOOT_B, help="부트스트랩 횟수 (C 는 사전 등록 값만)")
    ap.add_argument("--rerun", metavar="버그", help="C 다시 돌리기 - 문장과 다르게 구현된 버그 설명 (최대 2번)")
    args = ap.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    except AttributeError:  # pragma: no cover - 테스트 캡처 등 reconfigure 없는 출력
        pass
    if args.spreads:
        print(f"틱 파일 {SPREAD_FROM} ~ {SPREAD_TO}")
        print("종목 | 개장 중앙값% (올림) | 그 밖 중앙값% (올림) | 틱 수 (개장 / 그 밖)")
        for code, (o, r, no, nr) in spread_table(Path(args.ticks_dir)).items():
            print(f"{code} | {o:.6f} ({round_up(o) if no else math.nan:.3f}) | {r:.6f} "
                  f"({round_up(r) if nr else math.nan:.3f}) | {no:,} / {nr:,}")
        return 0
    if not args.sample:
        ap.error("--sample C|E 또는 --spreads 가 필요합니다")
    if args.sample == "C":
        why = c_run_refusal(args.rerun, args.boot)
        if why:
            print(why)
            return 2
    data = load_bars(Path(args.bars))
    if not data.calendar:
        print(f"분봉이 없습니다: {args.bars}")
        return 2
    ts = datetime.now().isoformat(timespec="seconds")
    meta = {"ts": ts, "head": git_head(), "spec_sha256": file_sha256(SPEC_PATH), "script_sha256": file_sha256(SCRIPT_PATH),
            "official": args.sample == "C", "python": platform.python_version(), "numpy": np.__version__,
            "pandas": pd.__version__, "rerun": args.rerun if args.sample == "C" else None}
    harness = build_harness(data, args.sample)
    print(render_harness(harness, meta, args.sample), flush=True)
    run = {**meta, "sample": args.sample, "boot": args.boot, "bars": str(args.bars)}
    append_run(RUNS_LOG, {**run, "event": "start"})
    res = evaluate(data, args.sample, b=args.boot, harness=harness)
    print(render_results(res))
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    result_path = out / f"scalp-final-test-{args.sample}-{ts.replace(':', '').replace('-', '')}.json"
    result_path.write_text(json.dumps({**meta, **res}, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    append_run(RUNS_LOG, {**run, "event": "result", "verdict": res["verdict"], "selected": res["selected"],
                          "result_file": result_path.name, "result_sha256": file_sha256(result_path)})
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
