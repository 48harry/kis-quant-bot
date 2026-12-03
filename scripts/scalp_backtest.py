"""
초단타 엔진 재생 백테스트

    # 봇이 기록한 실제 1초 틱 (logs/ticks-날짜.jsonl)
    python scripts/scalp_backtest.py --ticks logs/ticks-2026-09-29.jsonl --code 069500
    # 1분봉 CSV (t=HHMMSS 또는 datetime, open/high/low/close) → 봉마다 4개 틱으로 펼쳐 근사
    python scripts/scalp_backtest.py --bars kodex200_1m.csv --date 2026-09-28
    # 파라미터 바꿔 보기 / 여러 조합 비교
    python scripts/scalp_backtest.py --ticks ... --set mode=reversion take_profit_pct=0.2
    python scripts/scalp_backtest.py --ticks ... --grid take_profit_pct=0.15,0.25 stop_loss_pct=0.1,0.2
    # 매수를 매수1 지정가로 내는 가정 (10초 안에 안 닿으면 취소) - 스프레드 비용 절감·역선택 측정용
    python scripts/scalp_backtest.py --ticks ... --fill maker --maker-wait 10
    # 여러 종목을 하루씩 함께 - 기준 종목(설정 scalp_regime_ref)의 1단계 시장 국면·시장 스탠스를 실시간처럼 주입
    python scripts/scalp_backtest.py --all-codes --ticks "logs/real/ticks-2026-10-*" --profile real --cap 100000 \\
        --grid stance=0,1 --per-day
    # 같은 방식으로 1분봉 폴더의 여러 날 (봉마다 4틱 근사)
    python scripts/scalp_backtest.py --all-codes --bars-days logs/real/bars --from 2025-10-10 --to 2026-10-06 --profile real

틱 파일 재생은 그날 1분봉 파일(``<틱 폴더>/bars`` 또는 ``<틱 폴더>/../real/bars`` 의 ``<코드>-YYYYMMDD.csv``,
fetch_bars.py 로 받음)이
있으면 실시간 봇처럼 시가(09:00 봉)와 첫 틱 이전 분봉으로 엔진을 채우고 시작한다 - 봇이 장중에 켜진 날 첫 틱을 시가로
보면 1단계 일간 국면이 틀어진다. ``--no-anchor`` 로 끈다.

여러 종목 재생(``--all-codes``)의 기준 종목 전일 종가(시장 스탠스)는 일봉 CSV(``--daily-dir``) → 전날 1분봉 마지막 종가
→ 전 틱 파일의 마지막 기준 종목 틱(근사, 15:00 이후 틱만) 순으로 찾는다. 휴장일 표가 없어 그 날짜가 전 거래일인지는 다른
종목·다른 자료로 확인하고(`MarketData`), 확인되지 않으면 그날 스탠스는 중립이다. 분봉이 없는 날 시가는 일봉 CSV 의 그날
시가로 채운다. 매수는 main 처럼 짝 종목(정방향 ↔ 인버스 동시 보유 금지)과 1회 주문 상한(``--cap``, 줄이고 1주도 안 되면
300초 대기)을 본다. 인버스 판별(시장 스탠스를 넣지 않음)은 실시간과 같은 종목명 규칙이고 이름은 후보 목록 + ``--profile``
관심종목에서 온다. 계좌 쪽 확인(국면 검토·비중·매수 가능·손실 한도)은 섀도처럼 보지 않는다.

주의: 분봉 근사는 봉 안의 실제 경로를 모르므로 결과가 거칠다. 전략 확정은 실제 틱 기록으로 한다.
"""

from __future__ import annotations

import argparse
import glob
import itertools
import os
import re
import sys
from collections import Counter
from dataclasses import dataclass, field, fields, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, FrozenSet, Iterable, Iterator, List, Mapping, Optional, Sequence, Set, Tuple, Union

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402

from strategy_builder.runtime import BotSettings  # noqa: E402
from strategy_builder.runtime.log_analysis import parse_jsonl_line  # noqa: E402
from strategy_builder.runtime.logfiles import open_text  # noqa: E402
from strategy_builder.runtime.presets import PRESETS, preset_scalp_params  # noqa: E402
from strategy_builder.runtime.settings import KNOWN_INVERSE_PAIRS  # noqa: E402
from strategy_builder.runtime.universe import ETF_CATALOG  # noqa: E402
from strategy_builder.strategies.market_stance import GRADES, applies_to  # noqa: E402

from strategy_builder.strategies.scalper import (  # noqa: E402
    ScalpDecision, ScalpEngine, ScalpParams, Trade, simulate_fill, summarize_trades,
)

_FIELD_TYPES = {f.name: f.type for f in fields(ScalpParams)}  # 필드 → 선언 타입 (from __future__ 라 문자열)

Tick = Tuple[float, float, Optional[float], Optional[float], Optional[float], Optional[float]]
# (epoch 초, 현재가, 매수잔량, 매도잔량, 매수1호가, 매도1호가) - 엔진 on_tick 인자 순서

DEFAULT_NAMES = {item.code: item.name for item in ETF_CATALOG}  # 틱·분봉에는 종목명이 없다 - 인버스 판별(시장 스탠스)용
NO_STANCE = "없음"  # 기준 종목 등급이 없을 때 (기준 종목 없음·전일 종가 없음·09:00 전)
CAP_WAIT_SEC = 300.0  # 1주 가격이 주문 상한을 넘을 때 main 이 다시 보기까지 기다리는 초
CAP_REASON = "1주 가격이 주문 상한 초과"
PAIR_WAIT_SEC = 5.0  # 짝 종목이 보유·주문 중일 때 main 이 다시 보기까지 기다리는 초
TICK_CLOSE_MIN = "150000"  # 전 틱 파일의 마지막 기준 종목 틱이 이 시각 이후일 때만 전일 종가 근사로 쓴다 (일찍 멈춘 날 제외)
CLOSE_HHMMSS = "153000"  # 정규장 마지막 봉 (종가 단일가)
_DAY_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_BAR_FILE_RE = re.compile(r"^(?P<code>\w+)-(?P<day>\d{8})\.csv$")


def _tick_records(path: str) -> Iterator[Tuple[Optional[str], Tick]]:
    """틱 파일의 (종목코드, Tick) 를 파일 순서대로. 깨진 줄·필드 누락 줄은 건너뛴다.

    Args:
        path: 틱 JSONL 경로 (.gz 도 되고, 압축된 날짜를 예전 이름으로 줘도 찾아 읽는다).

    Yields:
        (종목코드 또는 None, Tick). 호가·잔량 필드가 없으면 None.
    """
    with open_text(path) as f:
        for line in f:
            r = parse_jsonl_line(line)
            if r is None:
                continue
            try:
                ts = datetime.fromisoformat(r["ts"]).timestamp()
                price = float(r["price"])
            except (KeyError, TypeError, ValueError):
                continue
            yield r.get("code"), (ts, price, r.get("bid_vol"), r.get("ask_vol"), r.get("bid1"), r.get("ask1"))


def ticks_from_jsonl(path: str, code: Optional[str]) -> Iterator[Tick]:
    """main.record_tick 이 쓴 틱 파일. 깨진 줄·필드 누락 줄은 건너뛴다

    Args:
        path: logs/ticks-날짜.jsonl 경로 (UTF-8, 1줄=JSON). 봇이 압축한 .jsonl.gz 도 되고, 압축된 날짜를
            예전 이름(.jsonl)으로 줘도 찾아 읽는다.
        code: 이 종목코드의 틱만 (None/빈 값이면 전부).

    Yields:
        파일 순서대로의 Tick. 호가·잔량 필드가 없으면 None.
    """
    for c, tick in _tick_records(path):
        if not code or c == code:
            yield tick


def ticks_by_code(path: str) -> Dict[str, List[Tick]]:
    """틱 파일 하나를 종목별 시각순 Tick 목록으로 (종목코드가 없는 줄은 버린다).

    Args:
        path: 틱 JSONL 경로.

    Returns:
        {종목코드: [Tick, ...]} (시각 오름차순).
    """
    out: Dict[str, List[Tick]] = {}
    for c, tick in _tick_records(path):
        if c:
            out.setdefault(str(c), []).append(tick)
    for ticks in out.values():
        ticks.sort(key=lambda t: t[0])
    return out


def ticks_from_bars(path: str, day: str) -> Iterator[Tick]:
    """1분봉 CSV 를 봉마다 15초 간격 틱 4개로 펼친다 (봉 안 경로를 모르는 근사).

    양봉은 시가→저가→고가→종가, 음봉은 시가→고가→저가→종가 순서로 가정한다.
    정규장(09:00:00~15:30:00) 밖의 봉은 버린다. 호가·잔량은 없음(None).

    Args:
        path: ``t``(HHMMSS, 앞자리 0 보충)·open·high·low·close 열이 있는 CSV.
        day: 봉 날짜 (YYYY-MM-DD) - t 와 합쳐 시각을 만든다.

    Yields:
        Tick.
    """
    df = pd.read_csv(path, dtype={"t": str})
    for _, b in df.iterrows():
        t = str(b["t"]).zfill(6)
        if not ("090000" <= t <= "153000"):
            continue
        base = datetime.strptime(f"{day} {t}", "%Y-%m-%d %H%M%S").timestamp()
        up = b["close"] >= b["open"]
        path_ = [b["open"], b["low"], b["high"], b["close"]] if up else [b["open"], b["high"], b["low"], b["close"]]
        for i, px in enumerate(path_):
            yield base + i * 15, float(px), None, None, None, None


def load_anchor(bars_path: Path, first_ts: float) -> Tuple[Optional[float], List[Tuple[float, float]]]:
    """1분봉 파일에서 그날 시가와 첫 틱 이전 분봉 종가를 읽는다 (재생을 실시간 워밍업과 같게 시작하려고).

    Args:
        bars_path: ``t``(HHMMSS)·open·close 열이 있는 그날 1분봉 CSV.
        first_ts: 재생할 첫 틱 시각(epoch 초) - 봉 종가 시각(봉 시작 + 59초)이 이보다 앞선 봉만 쓴다.

    Returns:
        (09:00:00 봉 시가 또는 그 봉이 없으면 None, [(봉 종가 시각, 종가), ...]).
    """
    df = pd.read_csv(bars_path, dtype={"t": str})
    day = datetime.fromtimestamp(first_ts).strftime("%Y-%m-%d")
    day_open, points = None, []
    for _, b in df.iterrows():
        t = str(b["t"]).zfill(6)
        if t == "090000" and b["open"] > 0:
            day_open = float(b["open"])
        ts = datetime.strptime(f"{day} {t}", "%Y-%m-%d %H%M%S").timestamp() + 59
        if "090000" <= t <= "153000" and ts < first_ts and b["close"] > 0:
            points.append((ts, float(b["close"])))
    return day_open, points


def bars_dirs(ticks_path: str, bars_dir: Optional[str] = None) -> List[Path]:
    """틱 파일의 1분봉 폴더 후보 (찾는 순서) - 시가·워밍업(`find_bars`)과 전일 종가(`MarketData.prev_close`)가 같이 쓴다.

    bars_dir 를 주면 거기만, 아니면 틱 폴더/bars → 틱 폴더/../real/bars (logs/demo 틱도 시세는 real 폴더).

    Args:
        ticks_path: 틱 파일 경로.
        bars_dir: 직접 지정한 분봉 폴더.

    Returns:
        폴더 경로 목록 (없는 폴더도 들어 있다).
    """
    here = Path(ticks_path).resolve().parent
    return [Path(bars_dir)] if bars_dir else [here / "bars", here.parent / "real" / "bars"]


def find_bars(ticks_path: str, code: Optional[str], first_ts: float, bars_dir: Optional[str] = None) -> Optional[Path]:
    """틱 파일 날짜·종목의 1분봉 파일 경로 - `bars_dirs` 순서로 그 파일이 있는 첫 폴더 (없으면 None).

    Args:
        ticks_path: 틱 파일 경로.
        code: 종목코드 (없으면 찾지 않음 - 여러 종목이 섞인 재생).
        first_ts: 첫 틱 시각 (날짜를 정한다).
        bars_dir: 직접 지정한 분봉 폴더.

    Returns:
        ``<코드>-YYYYMMDD.csv`` 경로 또는 None.
    """
    if not code:
        return None
    name = f"{code}-{datetime.fromtimestamp(first_ts):%Y%m%d}.csv"
    return next((d / name for d in bars_dirs(ticks_path, bars_dir) if (d / name).is_file()), None)


def run(ticks: List[Tick], params: ScalpParams, optimistic: bool = False, fill: str = "taker",
        maker_wait_sec: float = 10.0, stats: Optional[Dict[str, int]] = None,
        day_open: Optional[float] = None, warmup: Optional[List[Tuple[float, float]]] = None) -> ScalpEngine:
    """시장가 체결: 매수는 매도1, 매도는 매수1 호가 (호가가 없거나 optimistic 이면 현재가)

    실시간 봇과 같은 ScalpEngine 으로 틱을 재생하고, 엔진 결정을 곧바로 체결로 통지한다
    (`simulate_fill` - 섀도 매매와 같은 규칙, 주문 실패·부분 체결은 없다고 가정).
    fill="maker" 면 신규 매수만 결정 시점의 매수1 지정가로 내고(추가매수는 시장가 - 지정가 대기 동안 엔진이
    결과 대기라 익절·트레일링·보유시간 청산이 멈추므로), maker_wait_sec 안에 매도1이 그 값
    이하로 내려오거나 현재가가 그 값보다 낮아지면(대기열 뒤라도 확실히 체결) 지정가로 체결, 아니면 취소한다
    (`order_failed`). 매도는 그대로 시장가. 호가가 없는 결정은 시장가로 처리한다.
    데이터가 끝날 때 보유 중이면 마지막 틱에서 청산한다.

    Args:
        ticks: 시간순 Tick 목록 (비어 있지 않아야 함).
        params: 엔진 파라미터.
        optimistic: True 면 항상 현재가로 체결.
        fill: "taker"(시장가) 또는 "maker"(매수 지정가).
        maker_wait_sec: 지정가 매수 대기 초.
        stats: 주어지면 지정가 매수 시도·체결 횟수를 ``maker_orders``/``maker_fills`` 에 더한다.
        day_open: 그날 시가 (실시간 워밍업의 KIS 시가에 해당, 없으면 첫 정규장 틱).
        warmup: 첫 틱 이전 그날 분봉 종가 [(epoch 초, 가격)] - 실시간 워밍업처럼 지표만 채운다.

    Returns:
        재생을 마친 엔진 (``trades`` 에 거래 기록).
    """
    eng = ScalpEngine(params)
    day = datetime.fromtimestamp(ticks[0][0]).strftime("%Y%m%d")
    if day_open:
        eng.set_day_open(day_open, day)
    if warmup:
        eng.seed(warmup, day)
    resting: Optional[Tuple[ScalpDecision, float, float]] = None  # (결정, 지정가, 낸 시각)
    for ts, px, bv, av, b1, a1 in ticks:
        if resting is not None:
            d, limit, placed = resting
            if (a1 and a1 <= limit) or px < limit:
                eng.confirm_buy(d.qty, limit, ts)
                resting = None
                if stats is not None:
                    stats["maker_fills"] = stats.get("maker_fills", 0) + 1
            elif ts - placed > maker_wait_sec:
                eng.order_failed(ts, 0.0, "지정가 미체결")
                resting = None
        d = eng.on_tick(ts, px, bv, av, b1, a1)
        if d is None:
            continue
        if fill == "maker" and eng.pending == "BUY" and b1 and not optimistic:
            resting = (d, float(b1), ts)
            if stats is not None:
                stats["maker_orders"] = stats.get("maker_orders", 0) + 1
        else:
            simulate_fill(eng, d, ts, px, b1, a1, optimistic)
    if resting is not None:  # 데이터 끝까지 안 닿은 지정가는 취소
        eng.order_failed(ticks[-1][0], 0.0, "지정가 미체결")
    if eng.position:  # 데이터 끝: 마지막 가격으로 정리
        last = ticks[-1]
        eng.confirm_sell(last[1] if optimistic or not last[4] else float(last[4]), last[0], "데이터 종료")
    return eng


# =============================================================================
# 여러 종목 동시 재생 (--all-codes): 기준 종목의 1단계 시장 국면·시장 스탠스를 실시간(main)처럼 주입
# =============================================================================


@dataclass
class MarketDay:
    """여러 종목 재생의 하루치 입력.

    Attributes:
        day: 날짜 "YYYY-MM-DD".
        ticks: 종목코드 → 시각순 Tick.
        prev_close: 기준 종목 전일 종가 (없으면 그날 시장 스탠스 없음 = 중립).
        prev_src: 전일 종가 출처 ("일봉"/"분봉"/"틱(근사 HH:MM)"/"없음").
        anchors: 종목코드 → (그날 시가, 첫 틱 이전 분봉 종가) - 실시간 워밍업처럼 엔진을 채운다.
    """

    day: str
    ticks: Dict[str, List[Tick]]
    prev_close: Optional[float] = None
    prev_src: str = NO_STANCE
    anchors: Dict[str, Tuple[Optional[float], List[Tuple[float, float]]]] = field(default_factory=dict)


@dataclass
class MarketResult:
    """하루 여러 종목 재생 결과.

    Attributes:
        day: 날짜 "YYYY-MM-DD".
        trades: [(종목코드, 거래, 진입 시점 기준 종목 등급 또는 "없음")] 진입 시각순.
        ref_day_pct: 기준 종목의 마지막 전일 대비 % (등급을 못 정했으면 None).
        path: 기준 종목 등급이 바뀐 순서 (같은 등급이 이어지면 한 번).
        prev_src: 전일 종가 출처.
        engines: 종목코드 → 재생을 마친 엔진 (검사용 - `run_market_days` 는 메모리를 아끼려고 비운다).
    """

    day: str
    trades: List[Tuple[str, Trade, str]]
    ref_day_pct: Optional[float]
    path: List[str]
    prev_src: str
    engines: Dict[str, ScalpEngine]


def replay_pairs(explicit: Mapping[str, str]) -> Dict[str, str]:
    """재생에서 쓸 짝 종목 {코드: 짝코드} (대칭) - 설정의 명시 짝 + 알려진 인버스 짝(`KNOWN_INVERSE_PAIRS`).

    main `BotSettings.effective_pairs` 처럼 명시 짝이 먼저이고, 겹치는 자동 짝·자기 자신 짝은 건너뛴다. 관심종목 검사는
    하지 않는다 - 그날 데이터에 두 종목이 다 있을 때만 막힌다(실시간에서도 둘 다 관심종목이어야 짝이 된다).

    Args:
        explicit: 설정의 명시 짝 (`BotSettings.pairs`).

    Returns:
        양방향으로 채운 짝.
    """
    out: Dict[str, str] = {}
    for a, b in (*explicit.items(), *KNOWN_INVERSE_PAIRS.items()):
        if a != b and out.get(a, b) == b and out.get(b, a) == a:
            out[a], out[b] = b, a
    return out


def run_market(day: MarketDay, params: ScalpParams, ref: str, cap: float = 0.0, optimistic: bool = False,
               names: Optional[Mapping[str, str]] = None, pairs: Optional[Mapping[str, str]] = None) -> MarketResult:
    """하루치 여러 종목을 시각순으로 함께 재생한다 (같은 시각은 기준 종목 먼저 - 다른 종목이 갱신된 값을 받게).

    틱마다 main `_on_tick_scalp` 처럼 엔진에 넣는다: 시장 국면 = 기준 종목 엔진의 `regime`(기준 종목 자신은 없음),
    시장 스탠스 = 기준 종목 엔진의 `stance`(기준 종목 자신은 `self_stance` 로 그 틱의 자기 값, 인버스 - 실시간과 같은
    `applies_to`, 종목명에 '인버스' - 는 없음). 매수(신규·추가)는 main `_scalp_buy_block` 순서대로 짝 종목(짝이 보유·주문
    중이면 주문 없이 5초 대기)과 1회 주문 상한(cap > 0 이면 수량을 main `cap_order_qty` 처럼 cap // max(현재가, 매도1) 로
    줄이고, 1주도 안 되면 300초 대기)을 본다. 체결은 `simulate_fill`. 데이터가 끝날 때 남은 포지션은 마지막 틱에서 청산한다.

    Args:
        day: 하루치 입력.
        params: 모든 종목에 쓸 엔진 파라미터.
        ref: 기준 종목코드 (없거나 그날 틱이 없으면 국면·스탠스 주입 없음 = 중립).
        cap: 1회 주문 금액 상한(원, 0 = 없음).
        optimistic: True 면 현재가 체결.
        names: 종목코드 → 종목명 (인버스 판별, None 이면 `DEFAULT_NAMES` - 이름을 모르는 코드는 인버스가 아닌 것으로 본다).
        pairs: 짝 종목 {코드: 짝코드} (대칭, None 이면 알려진 인버스 짝 `replay_pairs({})`).

    Returns:
        하루 결과.
    """
    names = DEFAULT_NAMES if names is None else names
    pairs = replay_pairs({}) if pairs is None else pairs
    dkey = day.day.replace("-", "")
    engines: Dict[str, ScalpEngine] = {}
    stance_ok: Dict[str, bool] = {}  # 종목 → 시장 스탠스를 적용하는지 (인버스가 아님)
    for code in day.ticks:
        eng = ScalpEngine(params)
        stance_ok[code] = applies_to(names.get(code, ""))
        eng.self_stance = code == ref and stance_ok[code]
        day_open, warmup = day.anchors.get(code, (None, []))
        if day_open:
            eng.set_day_open(day_open, dkey)
        if code == ref and day.prev_close:  # seed 앞에서 - 워밍업 분봉으로도 등급을 미리 계산
            eng.set_prev_close(day.prev_close, dkey)
        if warmup:
            eng.seed(warmup, dkey)
        engines[code] = eng
    ref_eng = engines.get(ref)
    events = sorted(((t[0], 0 if code == ref else 1, code, t) for code, ticks in day.ticks.items() for t in ticks),
                    key=lambda e: e[:3])
    last: Dict[str, Tick] = {}
    grades: Dict[Tuple[str, float], str] = {}  # (종목, 진입 시각) → 진입 시점 기준 종목 등급
    path: List[str] = []
    for ts, _, code, tick in events:
        _, px, bv, av, b1, a1 = tick
        eng = engines[code]
        if ref_eng is not None:
            eng.market_regime = None if code == ref else ref_eng.regime
            if not eng.self_stance:
                eng.market_stance = ref_eng.stance if stance_ok[code] else None
        d = eng.on_tick(ts, px, bv, av, b1, a1)
        last[code] = tick
        now = ref_eng.stance if ref_eng is not None else None
        if code == ref and now is not None and (not path or path[-1] != now.grade):
            path.append(now.grade)
        if d is None:
            continue
        if d.action == "BUY":
            partner = pairs.get(code)
            other = engines.get(partner) if partner else None
            if other is not None and (other.position is not None or other.pending):
                eng.order_failed(ts, PAIR_WAIT_SEC, f"반대 종목({names.get(partner, partner)}) 보유 중")
                continue
            if cap > 0:
                qty = min(d.qty, int(cap // max(px, float(a1 or 0))))
                if qty < 1:
                    eng.order_failed(ts, CAP_WAIT_SEC, CAP_REASON)
                    continue
                if qty != d.qty:
                    d = replace(d, qty=qty)
        entering = d.action == "BUY" and eng.position is None
        simulate_fill(eng, d, ts, px, b1, a1, optimistic)
        if entering and eng.position is not None:
            grades[(code, eng.position.entry_ts)] = now.grade if now is not None else NO_STANCE
    for code, eng in engines.items():  # 데이터 끝: 마지막 가격으로 정리
        t = last.get(code)
        if eng.position is not None and t is not None:
            eng.confirm_sell(t[1] if optimistic or not t[4] else float(t[4]), t[0], "데이터 종료")
    trades = sorted(((code, t, grades.get((code, t.entry_ts), NO_STANCE))
                     for code, eng in engines.items() for t in eng.trades), key=lambda x: x[1].entry_ts)
    final = ref_eng.stance if ref_eng is not None else None
    return MarketResult(day.day, trades, final.day_pct if final is not None else None, path, day.prev_src, engines)


def _next_weekday(d: date) -> date:
    """d 다음 평일 (휴장일은 모름)."""
    d += timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def _read_daily(path: Path) -> Optional[pd.DataFrame]:
    """일봉 CSV(date=YYYYMMDD·open·close) → date 열을 날짜로 바꾼 표 (날짜순). 빈 파일·그 열이 없는 파일
    (예: fetch_daily 의 names.csv)은 None."""
    try:
        columns = set(pd.read_csv(path, nrows=0).columns)
    except pd.errors.EmptyDataError:
        return None
    if not {"date", "open", "close"} <= columns:
        return None
    df = pd.read_csv(path, dtype={"date": str}, usecols=["date", "open", "close"])
    df["date"] = pd.to_datetime(df["date"], format="%Y%m%d").dt.date
    return df.sort_values("date", ignore_index=True)


def _bars_close(path: Path) -> Optional[float]:
    """1분봉 파일의 정규장(15:30 종가 단일가 봉까지) 마지막 종가 (없으면 None)."""
    df = pd.read_csv(path, dtype={"t": str})
    df = df[(df["t"].str.zfill(6) <= CLOSE_HHMMSS) & (df["close"] > 0)]
    return float(df["close"].iloc[-1]) if not df.empty else None


class MarketData:
    """여러 종목 재생이 전일 종가·시가를 찾는 시세 자료 - 일봉 CSV 폴더와 1분봉 폴더들 (한 번 읽어 날마다 쓴다).

    휴장일 표가 없어 쓰려는 날짜가 재생 날의 전 거래일인지는 자료끼리 확인한다(`_confirms`): 사이에 평일이 없으면 그렇고,
    평일이 있으면 다른 자료(다른 종목·다른 폴더·일봉 ↔ 분봉)가 그 구간 앞뒤로 있고 그 평일들에는 없을 때만(= 휴장일)
    그렇다. 다른 자료에 그 평일이 있으면 이 자료가 빠진 것(예: 전날 1분봉 파일만 없음)이고, 확인할 자료가 없으면 알 수
    없어 쓰지 않는다 - 틀린 전일 종가로 등급을 매기느니 그날 스탠스를 중립으로 둔다.

    Attributes:
        daily: 종목코드 → 일봉 표 (date·open·close, 날짜순).
    """

    def __init__(self, daily_dir: Optional[Path] = None) -> None:
        """일봉 CSV 폴더를 읽는다 (폴더가 없으면 빈 자료, 일봉이 아닌 CSV 는 건너뛴다).

        Args:
            daily_dir: 일봉 CSV 폴더 (None = 안 봄).
        """
        self.daily: Dict[str, pd.DataFrame] = {}
        self._bars: Dict[Path, Dict[str, List[date]]] = {}  # 1분봉 폴더 → 종목코드 → 파일이 있는 날짜
        self._sources: Dict[Tuple[str, str], Tuple[FrozenSet[date], date, date]] = {}  # (자료, 코드) → (날짜, 처음, 끝)
        folder = Path(daily_dir) if daily_dir is not None else None
        for path in sorted(folder.glob("*.csv")) if folder is not None and folder.is_dir() else []:
            df = _read_daily(path)
            if df is not None and not df.empty:
                self.daily[path.stem] = df
                self._add_source(("일봉", path.stem), df["date"])

    def _add_source(self, key: Tuple[str, str], days: Iterable[date]) -> None:
        """거래일 확인에 쓸 자료 하나를 등록한다.

        Args:
            key: (자료 이름 - "일봉" 또는 1분봉 폴더 경로, 종목코드).
            days: 그 자료에 있는 날짜 (비어 있지 않음).
        """
        found = frozenset(days)
        self._sources[key] = (found, min(found), max(found))

    def bars_days(self, folder: Path, code: str) -> List[date]:
        """folder 에 있는 code 의 1분봉 파일 날짜 (오름차순). 폴더는 처음 물을 때 한 번 훑어 모든 종목을 확인 자료로 둔다.

        Args:
            folder: 1분봉 폴더 (없으면 빈 목록).
            code: 종목코드.

        Returns:
            날짜 목록.
        """
        folder = Path(folder)
        if folder not in self._bars:
            found: Dict[str, List[date]] = {}
            for path in folder.glob("*-*.csv") if folder.is_dir() else []:
                m = _BAR_FILE_RE.match(path.name)
                if m:
                    found.setdefault(m["code"], []).append(datetime.strptime(m["day"], "%Y%m%d").date())
            for c, days in found.items():
                days.sort()
                self._add_source((str(folder), c), days)
            self._bars[folder] = found
        return self._bars[folder].get(code, [])

    def _confirms(self, used: date, day: date, own: Optional[Tuple[str, str]] = None) -> bool:
        """used 가 day 의 전 거래일로 확인되는지 (규칙은 클래스 설명).

        Args:
            used: 쓰려는 값의 날짜 (그 자료에서 day 앞 마지막 날).
            day: 재생할 날짜.
            own: 그 값의 자료 (확인 자료에서 뺀다 - 자기 자료의 빈 날로 자기를 확인하지 않게).

        Returns:
            확인되면 True.
        """
        gap: List[date] = []
        d = _next_weekday(used)
        while d < day:
            gap.append(d)
            d = _next_weekday(d)
        if not gap:
            return True
        others = [v for k, v in self._sources.items() if k != own]
        if any(g in days for days, _, _ in others for g in gap):
            return False  # 다른 자료에는 있는 평일 - 이 자료의 그날이 빠졌다
        return any(first <= used and last >= day for _, first, last in others)

    def daily_open(self, code: str, day: date) -> Optional[float]:
        """일봉 CSV 의 그날 시가 (분봉이 없는 날 시가 대신 - 실시간 워밍업은 KIS 일봉 시가를 쓴다).

        Args:
            code: 종목코드.
            day: 날짜.

        Returns:
            시가 (0 보다 큼) 또는 None.
        """
        df = self.daily.get(code)
        row = df[df["date"] == day] if df is not None else None
        value = float(row["open"].iloc[0]) if row is not None and not row.empty else 0.0
        return value if value > 0 else None

    def prev_close(self, ref: str, day: date, bars_dirs: Sequence[Path] = (),
                   prev_tick: Optional[Tuple[date, float, str]] = None) -> Tuple[Optional[float], str]:
        """기준 종목의 그날 전일 종가와 출처.

        순서: 일봉 CSV(`<daily_dir>/<ref>.csv`)의 day 앞 마지막 행 → 1분봉 폴더들(순서대로)의 day 앞 마지막 파일의 정규장
        마지막 종가 → 직전 틱 파일의 마지막 기준 종목 틱(근사 - 그 틱이 `TICK_CLOSE_MIN` 이후일 때만: 봇이 일찍 멈춘 날의
        장중 가격을 종가로 쓰지 않게. 15:20~15:30 종가 단일가 동안의 폴링 가격은 마지막 체결가라 공식 종가와 조금 다를 수
        있다). 모두 그 날짜가 전 거래일로 확인될 때만 쓴다(`_confirms`).

        Args:
            ref: 기준 종목코드.
            day: 재생할 날짜.
            bars_dirs: 1분봉 폴더들 (찾는 순서, 없는 폴더는 건너뜀).
            prev_tick: (직전 틱 파일 날짜, 그 파일의 마지막 기준 종목 가격, 그 틱 시각 "HHMMSS") 또는 None.

        Returns:
            (전일 종가 또는 None, "일봉"/"분봉"/"틱(근사 HH:MM)"/"없음").
        """
        folders = [Path(f) for f in bars_dirs]
        for folder in folders:
            self.bars_days(folder, ref)  # 다른 자료의 확인에도 쓰려고 먼저 훑는다
        df = self.daily.get(ref)
        before = df[df["date"] < day] if df is not None else None
        if before is not None and not before.empty and self._confirms(before["date"].iloc[-1], day, ("일봉", ref)):
            value = float(before["close"].iloc[-1])
            if value > 0:
                return value, "일봉"
        for folder in folders:
            days = [d for d in self.bars_days(folder, ref) if d < day]
            if days and self._confirms(days[-1], day, (str(folder), ref)):
                value = _bars_close(folder / f"{ref}-{days[-1]:%Y%m%d}.csv")
                if value:
                    return value, "분봉"
        if prev_tick is not None:
            tick_day, price, hhmmss = prev_tick
            if price > 0 and hhmmss >= TICK_CLOSE_MIN and self._confirms(tick_day, day):
                return float(price), f"틱(근사 {hhmmss[:2]}:{hhmmss[2:4]})"
        return None, NO_STANCE


def tick_day_files(patterns: List[str]) -> List[Tuple[str, str]]:
    """--ticks 인자(파일·글롭) → [(날짜 "YYYY-MM-DD", 경로)] 날짜순.

    ``.jsonl`` 로 끝나는 글롭은 압축본(``.jsonl.gz``)도 찾고, 같은 날짜가 둘 다면 원본을 쓴다. 날짜는 파일 이름에서,
    없으면 첫 틱 시각에서 정한다.

    Args:
        patterns: 파일 경로·글롭 목록.

    Returns:
        날짜순 (날짜, 경로) 목록 (맞는 파일이 없으면 빈 목록).
    """
    found: List[str] = []
    for pat in patterns:
        hits = glob.glob(pat) + (glob.glob(pat + ".gz") if pat.endswith(".jsonl") else [])
        found.extend(hits or [p for p in (pat, pat + ".gz") if os.path.isfile(p)][:1])
    by_day: Dict[str, str] = {}
    for p in sorted(set(found)):
        m = _DAY_RE.search(Path(p).name)
        day = m.group(1) if m else next((datetime.fromtimestamp(t[0]).strftime("%Y-%m-%d")
                                         for _, t in _tick_records(p)), None)
        if day is not None and (day not in by_day or not p.endswith(".gz")):
            by_day[day] = p
    return sorted(by_day.items())


def iter_tick_days(files: List[Tuple[str, str]], ref: str, daily_dir: Optional[Path],
                   bars_dir: Optional[str], anchor: bool = True) -> Iterator[MarketDay]:
    """틱 파일들 → 하루치 입력 (전일 종가·종목별 시가·워밍업 분봉 포함), 날짜순.

    Args:
        files: `tick_day_files` 결과.
        ref: 기준 종목코드.
        daily_dir: 일봉 CSV 폴더.
        bars_dir: 1분봉 폴더 (None 이면 틱 폴더 기준 후보 - `bars_dirs`).
        anchor: False 면 시가·워밍업을 채우지 않는다(``--no-anchor`` - 첫 틱부터 시작). 전일 종가는 그대로 찾는다.

    Yields:
        MarketDay.
    """
    data = MarketData(daily_dir)
    prev: Optional[Tuple[date, float, str]] = None
    for day, path in files:
        ticks = ticks_by_code(path)
        d = date.fromisoformat(day)
        prev_close, src = data.prev_close(ref, d, bars_dirs(path, bars_dir), prev)
        anchors: Dict[str, Tuple[Optional[float], List[Tuple[float, float]]]] = {}
        if anchor:
            for code, tl in ticks.items():
                bars = find_bars(path, code, tl[0][0], bars_dir)
                anchors[code] = load_anchor(bars, tl[0][0]) if bars is not None else (data.daily_open(code, d), [])
        yield MarketDay(day, ticks, prev_close, src, anchors)
        last = ticks[ref][-1] if ticks.get(ref) else None
        prev = (d, last[1], datetime.fromtimestamp(last[0]).strftime("%H%M%S")) if last is not None else None


def iter_bar_days(bars_dir: str, date_from: str, date_to: str, ref: str,
                  daily_dir: Optional[Path]) -> Iterator[MarketDay]:
    """1분봉 폴더(``<코드>-YYYYMMDD.csv``)의 from~to 날짜 → 하루치 입력 (봉마다 4틱 근사), 날짜순.

    봉이 09:00 부터라 시가는 첫 틱이 정하므로 시가·워밍업은 채우지 않는다.

    Args:
        bars_dir: 1분봉 폴더.
        date_from: 시작 날짜 "YYYY-MM-DD" (포함).
        date_to: 끝 날짜 "YYYY-MM-DD" (포함).
        ref: 기준 종목코드.
        daily_dir: 일봉 CSV 폴더 (전일 종가).

    Yields:
        MarketDay.
    """
    data = MarketData(daily_dir)
    folder = Path(bars_dir)
    by_day: Dict[str, Dict[str, Path]] = {}
    for p in folder.glob("*-*.csv"):
        m = _BAR_FILE_RE.match(p.name)
        if m:
            day = f"{m['day'][:4]}-{m['day'][4:6]}-{m['day'][6:]}"
            if date_from <= day <= date_to:
                by_day.setdefault(day, {})[m["code"]] = p
    for day in sorted(by_day):
        ticks = {code: list(ticks_from_bars(str(p), day)) for code, p in sorted(by_day[day].items())}
        prev_close, src = data.prev_close(ref, date.fromisoformat(day), [folder])
        yield MarketDay(day, {c: t for c, t in ticks.items() if t}, prev_close, src)


def _combo_label(combo: Dict[str, str]) -> str:
    """조합 dict → 표시 이름 ("stance=1 cap=…", 없으면 "기본")."""
    return " ".join(f"{k}={v}" for k, v in combo.items()) or "기본"


def report_market(runs: List[Tuple[Dict[str, str], ScalpParams]], results: List[List[MarketResult]],
                  per_day: bool, show_trades: bool) -> None:
    """여러 종목 재생 결과 출력: (--per-day 면) 날짜별 표, 등급별 표, 조합별 요약 표 (마지막).

    요약: 거래 수·승률·거래당·총손익(`summarize_trades`) + 최악의 날(날짜 손익) + 기준 종목이 오른 날/내린 날 손익 합 +
    청산 사유. 등급별: 진입 시점 기준 종목 등급마다 거래 수·손익·거래당 평균(%).

    Args:
        runs: (조합 dict, 파라미터) 목록.
        results: 조합마다 날짜순 MarketResult 목록.
        per_day: True 면 날짜별 표를 찍는다.
        show_trades: True 이고 실행이 1개면 거래 목록을 찍는다.
    """
    rows = []
    for (combo, _), res in zip(runs, results, strict=True):
        label = _combo_label(combo)
        trades = [(r.day, code, t, g) for r in res for code, t, g in r.trades]
        days = [(r.day, sum(t.pnl for _, t, _ in r.trades), r.ref_day_pct) for r in res]
        if per_day:
            print(f"== {label} ==")
            table = [{"date": d, "전일종가": r.prev_src,
                      "전일대비": f"{r.ref_day_pct:+.2f}" if r.ref_day_pct is not None else "-",
                      "등급": "→".join(r.path) or NO_STANCE, "trades": len(r.trades), "pnl": round(p)}
                     for (d, p, _), r in zip(days, res, strict=True)]
            print(pd.DataFrame(table).to_string(index=False))
        by_grade = []
        for g in (*GRADES, NO_STANCE):
            ts = [t for _, _, t, grade in trades if grade == g]
            if ts:
                by_grade.append({"등급": g, "trades": len(ts), "pnl": round(sum(t.pnl for t in ts)),
                                 "avg_net_pct": round(sum(t.net_pct for t in ts) / len(ts), 4)})
        if by_grade:
            print(f"-- 등급별 ({label}) --")
            print(pd.DataFrame(by_grade).to_string(index=False))
        if show_trades and len(runs) == 1:
            for day, code, t, g in trades:
                print(f"  {day} {code} {datetime.fromtimestamp(t.entry_ts):%H:%M:%S}→"
                      f"{datetime.fromtimestamp(t.exit_ts):%H:%M:%S} {t.qty}주 {t.entry:,.0f}→{t.exit:,.0f} "
                      f"{t.net_pct:+.3f}% {t.pnl:+,.0f}원 [{g}] [{t.reason}]")
        worst = min(days, key=lambda x: x[1]) if days else None
        reasons = Counter(t.reason.split()[0] for _, _, t, _ in trades)
        rows.append({**combo, **summarize_trades([t for _, _, t, _ in trades]),
                     "worst_day": f"{worst[0]} {worst[1]:+,.0f}" if worst else "-",
                     "up_day_pnl": round(sum(p for _, p, pct in days if pct is not None and pct > 0)),
                     "down_day_pnl": round(sum(p for _, p, pct in days if pct is not None and pct < 0)),
                     "청산사유": dict(reasons)})
    with pd.option_context("display.width", 250, "display.max_columns", 30, "display.max_colwidth", 80):
        print(pd.DataFrame(rows).to_string(index=False))


def run_market_days(days: Iterator[MarketDay], runs: List[Tuple[Dict[str, str], ScalpParams]], ref: str,
                    cap: float, optimistic: bool, names: Optional[Mapping[str, str]] = None,
                    pairs: Optional[Mapping[str, str]] = None) -> List[List[MarketResult]]:
    """하루씩 읽어 모든 조합을 돌린다 (날마다 틱을 한 번만 읽고 결과의 엔진은 버린다 - 메모리에 하루치만 둔다).

    종목명을 모르는 코드(인버스인지 모름 - 시장 스탠스를 넣는다)는 처음 볼 때 한 번 알린다.

    Args:
        days: 하루치 입력 반복자.
        runs: (조합 dict, 파라미터) 목록.
        ref: 기준 종목코드.
        cap: 1회 주문 금액 상한(원, 0 = 없음).
        optimistic: True 면 현재가 체결.
        names: 종목코드 → 종목명 (`run_market`, None 이면 `DEFAULT_NAMES`).
        pairs: 짝 종목 (`run_market`).

    Returns:
        조합마다 날짜순 결과 목록 (`engines` 는 비어 있다).
    """
    known = DEFAULT_NAMES if names is None else names
    results: List[List[MarketResult]] = [[] for _ in runs]
    unnamed: Set[str] = set()
    for day in days:
        if day.prev_close is None:
            print(f"{day.day}: 전일 종가 없음 - 그날 시장 스탠스 중립")
        new = sorted(c for c in day.ticks if c not in known and c not in unnamed)
        if new:
            unnamed.update(new)
            print(f"종목명 모름: {', '.join(new)} - 인버스가 아닌 것으로 보고 시장 스탠스를 넣는다 "
                  "(설정 관심종목·후보 목록에 없는 코드)")
        for i, (_, params) in enumerate(runs):
            results[i].append(replace(run_market(day, params, ref, cap, optimistic, known, pairs), engines={}))
    return results


def parse_kv(items: List[str]) -> Dict[str, str]:
    """``--set``/``--grid`` 의 ``key=value`` 목록을 dict 로 (값은 문자열 그대로, 변환은 cast).

    Args:
        items: ``key=value`` 문자열 목록.

    Returns:
        {ScalpParams 필드명: 원문 값}.

    Raises:
        SystemExit: ``=`` 이 없거나 ScalpParams 에 없는 키일 때 (안내 문구와 함께 종료).
    """
    types = _FIELD_TYPES
    out = {}
    for it in items:
        if "=" not in it:
            raise SystemExit(f"key=value 형식이 아닙니다: {it!r}")
        k, v = it.split("=", 1)
        if k not in types:
            raise SystemExit(f"알 수 없는 파라미터: {k} (가능: {', '.join(sorted(types))})")
        out[k] = v
    return out


def cast(params: ScalpParams, key: str, raw: str) -> Union[str, bool, int, float]:
    """문자열 값을 ScalpParams 의 선언 타입으로 바꾼다 (현재 값의 타입이 아니라 - 설정에서 온 float 필드가 int 값일 수 있다).

    str·Literal 은 그대로, bool 은 1/true/on/yes(대소문자 무시)만 True, int 필드는 "3.0" 도 허용(정수로 버림),
    그 밖에는 float.

    Args:
        params: 현재 파라미터 (호환용, 타입은 필드 선언으로 정한다).
        key: ScalpParams 필드명.
        raw: 명령줄 원문 값.

    Returns:
        변환된 값.

    Raises:
        SystemExit: 숫자 필드인데 숫자가 아닐 때.
    """
    kind = str(_FIELD_TYPES[key]).split("[")[0].strip()  # "float", "int", "bool", "str", "Literal"
    if kind not in ("bool", "int", "float"):
        return raw
    try:
        if kind == "bool":
            return raw.strip().lower() in ("1", "true", "on", "yes")
        return int(float(raw)) if kind == "int" else float(raw)  # "3.0" 도 int 필드에 허용
    except ValueError:
        raise SystemExit(f"{key} 값이 숫자가 아닙니다: {raw!r}") from None


def main() -> None:
    """CLI 진입점: 틱을 읽어 한 번 또는 여러 파라미터 조합으로 재생하고 요약 표를 출력한다.

    - 입력은 ``--ticks``(틱 JSONL) / ``--bars``(1분봉 CSV) / ``--bars-days``(1분봉 폴더, ``--all-codes`` 전용) 중 하나.
      파일이 없거나 틱이 0개면 종료.
    - 시작 파라미터: 봇 설정 기본값(BotSettings().scalp_params()) → ``--profile``(해당 계좌의 저장된 설정, KIS_ENV 를 바꿔 읽음)
      → ``--preset``(프리셋의 초단타 값만 덮어씀) → ``--set``.
    - ``--compare-presets``: 모든 프리셋을 같은 틱으로 비교(금액 등 나머지는 시작 파라미터 그대로).
      아니면 ``--grid`` 의 모든 조합(없으면 1회)을 돌린다.
    - ``--trades``: 실행이 1회일 때만 거래 목록을 출력한다.
    - ``--fill maker``: 매수를 매수1 지정가로 가정(``--maker-wait`` 초 안에 안 닿으면 취소), 표에 체결률 추가 (한 종목만).
    - ``--all-codes``: 날마다 모든 종목을 함께 재생하며 기준 종목(``--ref``, 기본 설정 scalp_regime_ref)의 시장 국면·
      시장 스탠스를 주입한다. ``--cap`` 은 1회 주문 상한, ``--per-day`` 는 날짜별 표.
    KIS 를 호출하지 않으며 주문도 내지 않는다.
    """
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--ticks", nargs="+", help="logs/ticks-날짜.jsonl (--all-codes 면 여러 파일·글롭)")
    src.add_argument("--bars", help="1분봉 CSV")
    src.add_argument("--bars-days", help="1분봉 폴더 (<코드>-YYYYMMDD.csv) - --all-codes·--from·--to 와 함께")
    ap.add_argument("--code", help="틱 파일에서 사용할 종목코드")
    ap.add_argument("--date", default=datetime.now().strftime("%Y-%m-%d"), help="분봉 날짜 (YYYY-MM-DD)")
    ap.add_argument("--set", nargs="*", default=[], help="파라미터 key=value")
    ap.add_argument("--grid", nargs="*", default=[], help="파라미터 key=v1,v2 조합 비교")
    ap.add_argument("--trades", action="store_true", help="거래 목록 출력")
    ap.add_argument("--profile", choices=["demo", "real"], help="해당 계좌의 저장된 초단타 설정에서 시작")
    ap.add_argument("--preset", choices=[pr.key for pr in PRESETS], help="설정 프리셋에서 시작")
    ap.add_argument("--compare-presets", action="store_true", help="모든 프리셋을 같은 틱으로 비교")
    ap.add_argument("--optimistic", action="store_true", help="현재가 체결 가정 (기본: 매수 매도1·매도 매수1)")
    ap.add_argument("--fill", choices=["taker", "maker"], default="taker", help="매수 체결 방식 (maker = 매수1 지정가)")
    ap.add_argument("--maker-wait", type=float, default=10.0, help="지정가 매수 대기 초 (--fill maker)")
    ap.add_argument("--bars-dir", help="시가·워밍업용 1분봉 폴더 (기본: 틱 폴더/bars → 틱 폴더/../real/bars)")
    ap.add_argument("--no-anchor", action="store_true",
                    help="1분봉·일봉으로 시가·워밍업을 채우지 않음 (첫 틱부터 시작, --all-codes 틱 재생도)")
    ap.add_argument("--all-codes", action="store_true", help="날마다 모든 종목을 함께 재생 (시장 국면·시장 스탠스 주입)")
    ap.add_argument("--ref", help="시장 기준 종목 (기본: 설정 scalp_regime_ref)")
    ap.add_argument("--from", dest="date_from", help="--bars-days 시작 날짜 (YYYY-MM-DD)")
    ap.add_argument("--to", dest="date_to", help="--bars-days 끝 날짜 (YYYY-MM-DD)")
    ap.add_argument("--daily-dir", default=str(ROOT / "logs" / "daily"), help="전일 종가·시가용 일봉 CSV 폴더")
    ap.add_argument("--cap", type=float, default=0.0, help="1회 주문 금액 상한(원) 흉내 (--all-codes, 0 = 없음)")
    ap.add_argument("--per-day", action="store_true", help="날짜별 표 출력 (--all-codes)")
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    if args.bars_days and not args.all_codes:
        ap.error("--bars-days 는 --all-codes 와 함께 씁니다")
    if args.bars_days and not (args.date_from and args.date_to):
        ap.error("--bars-days 는 --from·--to 날짜가 필요합니다")
    if args.ticks and len(args.ticks) > 1 and not args.all_codes:
        ap.error("--ticks 여러 파일은 --all-codes 와 함께 씁니다")
    if args.all_codes and args.bars:
        ap.error("--all-codes 는 --bars(1분봉 파일 하나)와 함께 쓸 수 없습니다 - --bars-days 를 쓰세요")
    if args.all_codes and args.fill == "maker":
        ap.error("--all-codes 는 --fill maker 를 지원하지 않습니다")
    if not args.all_codes and "stance" in {*parse_kv(args.set), *parse_kv(args.grid)}:
        ap.error("stance(시장 스탠스)는 --all-codes 재생에서만 적용됩니다 - 단일 종목 재생은 기준 종목 등급을 넣지 않아 "
                 "켬/끔 결과가 같습니다")

    settings = BotSettings()  # 엔진 기본값이 아니라 봇이 기본 설정으로 쓰는 값
    if args.profile:
        os.environ["KIS_ENV"] = args.profile
        settings = BotSettings.load()
    base = settings.scalp_params()
    if args.preset:
        base = preset_scalp_params(args.preset, base)
    for k, v in parse_kv(args.set).items():
        base = replace(base, **{k: cast(base, k, v)})
    if args.compare_presets:  # 금액 등 나머지는 base 그대로, 프리셋 값만 바꿔 비교
        runs = [({"preset": pr.key}, preset_scalp_params(pr.key, base)) for pr in PRESETS]
    else:
        grid = {k: v.split(",") for k, v in parse_kv(args.grid).items()}
        combos = [dict(zip(grid, vals, strict=True)) for vals in itertools.product(*grid.values())] if grid else [{}]
        runs = []
        for combo in combos:
            p = base
            for k, v in combo.items():
                p = replace(p, **{k: cast(p, k, v)})
            runs.append((combo, p))

    if args.all_codes:
        ref = args.ref if args.ref is not None else settings.scalp_regime_ref
        daily_dir = Path(args.daily_dir) if args.daily_dir else None
        names = {**DEFAULT_NAMES, **settings.watchlist}  # 인버스 판별 - 틱·분봉에는 종목명이 없다
        pairs = replay_pairs(settings.pairs)
        if args.bars_days:
            days = iter_bar_days(args.bars_days, args.date_from, args.date_to, ref, daily_dir)
        else:
            files = tick_day_files(args.ticks)
            if not files:
                raise SystemExit(f"틱 파일이 없습니다: {' '.join(args.ticks)}")
            days = iter_tick_days(files, ref, daily_dir, args.bars_dir, anchor=not args.no_anchor)
        print(f"여러 종목 재생: 기준 종목 {ref or '없음'}, 1회 주문 상한 {args.cap:,.0f}원 (0 = 없음)")
        report_market(runs, run_market_days(days, runs, ref, args.cap, args.optimistic, names, pairs),
                      args.per_day, args.trades)
        return

    src_path = args.ticks[0] if args.ticks else args.bars
    if not (os.path.isfile(src_path) or (args.ticks and os.path.isfile(src_path + ".gz"))):
        ap.error(f"파일이 없습니다: {src_path}")
    ticks = list(ticks_from_jsonl(src_path, args.code) if args.ticks else ticks_from_bars(args.bars, args.date))
    if not ticks:
        raise SystemExit("틱이 없습니다")
    print(f"틱 {len(ticks)}개 ({datetime.fromtimestamp(ticks[0][0]):%H:%M:%S} ~ {datetime.fromtimestamp(ticks[-1][0]):%H:%M:%S}), "
          f"가격 {ticks[0][1]:,.0f} → {ticks[-1][1]:,.0f} ({(ticks[-1][1] / ticks[0][1] - 1) * 100:+.2f}%)")
    if any(p.stance for _, p in runs):
        print("참고: 단일 종목 재생은 시장 스탠스를 넣지 않는다 (설정의 시장 스탠스 켬은 결과에 없음 - --all-codes 로 비교)")
    day_open, warmup = None, []
    bars_path = None if args.no_anchor or not args.ticks else find_bars(src_path, args.code, ticks[0][0], args.bars_dir)
    if bars_path is not None:
        day_open, warmup = load_anchor(bars_path, ticks[0][0])
        print(f"시가·워밍업: {bars_path.name} (시가 {day_open:,.0f}, 첫 틱 이전 분봉 {len(warmup)}개)" if day_open
              else f"시가·워밍업: {bars_path.name} (09:00 봉 없음, 첫 틱 이전 분봉 {len(warmup)}개)")

    rows = []
    for combo, p in runs:
        stats: Dict[str, int] = {}
        eng = run(ticks, p, args.optimistic, args.fill, args.maker_wait, stats, day_open, warmup)
        s = summarize_trades(eng.trades)
        reasons = pd.Series([t.reason.split()[0] for t in eng.trades]).value_counts().to_dict() if eng.trades else {}
        if args.fill == "maker":
            s["체결률"] = round(stats.get("maker_fills", 0) / stats["maker_orders"], 2) if stats.get("maker_orders") else None
        rows.append({**combo, **s, "청산사유": reasons})
        if args.trades and len(runs) == 1:
            for t in eng.trades:
                print(f"  {datetime.fromtimestamp(t.entry_ts):%H:%M:%S}→{datetime.fromtimestamp(t.exit_ts):%H:%M:%S} "
                      f"{t.qty}주 {t.entry:,.0f}→{t.exit:,.0f} {t.net_pct:+.3f}% {t.pnl:+,.0f}원 "
                      f"(MFE {t.mfe_pct:+.2f}% / MAE {t.mae_pct:+.2f}%) [{t.reason}]")
    with pd.option_context("display.width", 200, "display.max_columns", 30, "display.max_colwidth", 80):
        print(pd.DataFrame(rows).to_string(index=False))


if __name__ == "__main__":
    main()
