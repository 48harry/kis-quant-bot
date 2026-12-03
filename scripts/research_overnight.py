"""
오버나잇 사전 등록 평가 (오프라인, KIS 호출 없음) - 스펙 docs/superpowers/specs/2026-10-30-overnight-design.md §6

    python scripts/research_overnight.py
    python scripts/research_overnight.py --daily-dir logs/daily --bars-dir logs/real/bars --start 2012-01-02

밤 수익 r = 시가ₜ / 종가ₜ₋₁ − 1 (이웃 거래일 - 주말·휴장 포함)에서 왕복 수수료·스프레드와 세금(해외지수 ETF 는 이익 난
밤에 15.4%, 손실과 상계 없음)을 뺀 순수익으로 후보를 본다. 규칙은 데이터를 보기 전에 스펙에 적었다:
통과 = (a) 전체 기간과 최근 기간(기본 2017~) 모두 평균 > 0, (b) 연도의 60% 이상에서 그해 합 > 0.
선택 = 통과 후보들의 공통 기간(가장 늦게 상장한 통과 후보부터)에서 연복리 순수익이 가장 높은 하나.
그 밖의 값(낙폭·최악의 밤·금→월·장중·매수 보유·120일선 변형·낙폭 한도 정지 횟수·분봉 시각 차이)은 보고만 한다.
입력 일봉은 scripts/fetch_daily.py 가 만든 수정주가(분배금 미포함).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, NamedTuple, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402


class Candidate(NamedTuple):
    """평가 후보 ETF.

    Attributes:
        label: 표에 쓸 이름.
        spread_pct: 왕복 스프레드 비용(%) - 매수는 매도1, 매도는 매수1 이라 한 번의 스프레드.
        taxed: 매매차익 과세(배당소득 15.4%) 여부 - 해외지수·금 ETF.
    """

    label: str
    spread_pct: float
    taxed: bool


CANDIDATES: Dict[str, Candidate] = {
    "069500": Candidate("코스피200", 0.02, False),
    "143850": Candidate("S&P500 선물(H)", 0.05, True),
    "133690": Candidate("나스닥100", 0.05, True),
    "360750": Candidate("S&P500", 0.05, True),
}
COMMISSION_PCT = 0.03  # 왕복 수수료(%) - 0.015% × 2
TAX_RATE = 0.154  # 해외지수 ETF 매매차익 배당소득세
MIN_YEAR_NIGHTS = 126  # 이보다 밤이 적은 해(반년 미만)는 연도 집계에서 뺀다
YEAR_SHARE = 0.6  # 통과 조건 (b): 플러스 해의 비율
DAYS_PER_YEAR = 252
BUY_BAR, SELL_BAR = "151500", "090500"  # 봇이 실제로 사고파는 무렵의 1분봉 (15:12~15:18 매수, 09:01~ 매도)
CLOSE_BAR, OPEN_BAR = "153000", "090000"


def load_ohlc(daily_dir: Path, code: str) -> pd.DataFrame:
    """일봉 CSV → 시가·종가 (날짜 인덱스, 시가·종가가 0 이하인 행은 버린다).

    Args:
        daily_dir: 일봉 폴더 (<코드>.csv, date 는 YYYYMMDD).
        code: 종목코드.

    Returns:
        열 open·close 의 DataFrame (날짜 오름차순).

    Raises:
        FileNotFoundError: 파일이 없을 때.
    """
    d = pd.read_csv(Path(daily_dir) / f"{code}.csv", dtype={"date": str})
    d.index = pd.to_datetime(d["date"], format="%Y%m%d")
    d = d[["open", "close"]].astype(float)
    return d[(d["open"] > 0) & (d["close"] > 0)].sort_index()


def night_returns(ohlc: pd.DataFrame) -> pd.Series:
    """밤 수익 = 그날 시가 / 전 거래일 종가 − 1 (첫 행은 전날이 없어 뺀다)."""
    return (ohlc["open"] / ohlc["close"].shift(1) - 1).iloc[1:]


def net_returns(r: pd.Series, spread_pct: float, taxed: bool) -> pd.Series:
    """밤 수익에서 왕복 비용(수수료 + 스프레드)과 세금(과세 ETF 는 이익 난 밤에만 15.4%)을 뺀다.

    Args:
        r: 밤 수익.
        spread_pct: 왕복 스프레드(%).
        taxed: 과세 ETF 여부.

    Returns:
        순수익.
    """
    net = r - (COMMISSION_PCT + spread_pct) / 100
    return net - TAX_RATE * r.clip(lower=0) if taxed else net


def yearly_sums(net: pd.Series) -> pd.Series:
    """해마다 순수익 합 (밤이 MIN_YEAR_NIGHTS 미만인 해는 뺀다 - 상장한 해·마지막 해의 짧은 구간)."""
    g = net.groupby(net.index.year)
    sums, counts = g.sum(), g.count()
    return sums[counts >= MIN_YEAR_NIGHTS]


def passes(net: pd.Series, recent_start: str) -> bool:
    """§6 통과 규칙: (a) 전체·최근 기간 평균 모두 > 0, (b) 연도의 60% 이상에서 그해 합 > 0.

    Args:
        net: 순수익.
        recent_start: 최근 기간 시작 (YYYY-MM-DD).

    Returns:
        통과 여부 (연도 집계가 비거나 최근 구간이 비면 False).
    """
    recent = net[net.index >= pd.Timestamp(recent_start)]
    ys = yearly_sums(net)
    if net.empty or recent.empty or ys.empty:
        return False
    return bool(net.mean() > 0 and recent.mean() > 0 and (ys > 0).mean() >= YEAR_SHARE)


def cagr(net: pd.Series) -> float:
    """연복리 = Π(1 + n)^(252 / 밤 수) − 1 (빈 값이면 0)."""
    if net.empty:
        return 0.0
    return float(np.prod(1 + net.to_numpy()) ** (DAYS_PER_YEAR / len(net)) - 1)


def select(nets: Mapping[str, pd.Series], passed: Iterable[str]) -> Optional[str]:
    """통과 후보들의 공통 기간(가장 늦게 시작한 통과 후보부터)에서 연복리가 가장 높은 후보 (없으면 None)."""
    ok = [c for c in passed if c in nets and not nets[c].empty]
    if not ok:
        return None
    start = max(nets[c].index[0] for c in ok)
    return max(ok, key=lambda c: cagr(nets[c][nets[c].index >= start]))


def max_drawdown(net: pd.Series) -> float:
    """밤 수익을 복리로 쌓은 자산의 최대 낙폭(%, 양수)."""
    if net.empty:
        return 0.0
    eq = np.cumprod(1 + net.to_numpy())
    peak = np.maximum.accumulate(np.concatenate([[1.0], eq]))[1:]
    return float(max(0.0, (1 - eq / peak).max() * 100))


def halt_count(net: pd.Series, limit_pct: float = 15.0) -> int:
    """오버나잇 낙폭 한도가 걸렸을 횟수 - 누적 손익(예산 대비 %, 단순 합)이 고점보다 한도 이상 빠지면 1회,
    그때 누적을 새 고점으로 ('재개' - 스펙 §4-4). 고점은 0 에서 시작한다.

    Args:
        net: 밤마다 예산 대비 순수익.
        limit_pct: 한도(%).

    Returns:
        정지 횟수.
    """
    cum = peak = 0.0
    n = 0
    for v in net.to_numpy() * 100:
        cum += v
        peak = max(peak, cum)
        if peak - cum >= limit_pct - 1e-9:
            n += 1
            peak = cum
    return n


def ma_filtered(net: pd.Series, ohlc: pd.DataFrame, days: int = 120) -> pd.Series:
    """전날 종가가 전날까지의 days 일 평균보다 높은 밤만 남긴 순수익 (나머지 밤은 0 - 현금). 참고용 변형."""
    above = ohlc["close"] > ohlc["close"].rolling(days).mean()
    prev_above = above.shift(1, fill_value=False).reindex(net.index, fill_value=False).astype(bool)
    return net.where(prev_above, 0.0)


def _bars(path: Path) -> Dict[str, tuple]:
    """1분봉 CSV → {HHMMSS: (시가, 종가)}."""
    d = pd.read_csv(path, dtype={"t": str})
    return {str(r.t): (float(r.open), float(r.close)) for r in d.itertuples()}


def minute_timing(bars_dir: Path, code: str = "069500") -> Dict[str, float]:
    """봇의 실제 보유 구간(15:15 → 다음 날 09:05)과 '종가 → 시가'의 밤 수익 비교 (1분봉, 이웃한 파일끼리).

    Args:
        bars_dir: 1분봉 폴더 (<코드>-YYYYMMDD.csv).
        code: 종목코드.

    Returns:
        nights(짝지은 밤 수), close_open_mean, bot_window_mean(평균), close_open_cum, bot_window_cum(복리 누적).
        필요한 봉이 없는 밤은 뺀다.
    """
    files = sorted(Path(bars_dir).glob(f"{code}-*.csv")) if Path(bars_dir).is_dir() else []
    days = [_bars(f) for f in files]
    co: List[float] = []
    bw: List[float] = []
    for prev, cur in zip(days, days[1:], strict=False):  # 이웃한 두 날씩 (뒤쪽이 하나 짧다)
        if not all(k in prev for k in (BUY_BAR, CLOSE_BAR)) or not all(k in cur for k in (OPEN_BAR, SELL_BAR)):
            continue
        co.append(cur[OPEN_BAR][0] / prev[CLOSE_BAR][1] - 1)
        bw.append(cur[SELL_BAR][0] / prev[BUY_BAR][1] - 1)
    if not co:
        return {"nights": 0, "close_open_mean": 0.0, "bot_window_mean": 0.0, "close_open_cum": 0.0,
                "bot_window_cum": 0.0}
    return {"nights": len(co), "close_open_mean": float(np.mean(co)), "bot_window_mean": float(np.mean(bw)),
            "close_open_cum": float(np.prod(1 + np.array(co)) - 1), "bot_window_cum": float(np.prod(1 + np.array(bw)) - 1)}


def _pct(v: float) -> str:
    """비율 → % 문자열 (소수 둘째 자리)."""
    return f"{v * 100:+.2f}%"


def main(argv: Optional[List[str]] = None) -> int:
    """CLI: 후보마다 통과 여부·연복리·참고값을 표로, 그다음 선택 결과와 분봉 시각 차이를 출력한다.

    Args:
        argv: 인자 목록 (None 이면 sys.argv).

    Returns:
        종료 코드 0.
    """
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--daily-dir", default=str(ROOT / "logs" / "daily"), help="일봉 폴더")
    ap.add_argument("--bars-dir", default=str(ROOT / "logs" / "real" / "bars"), help="1분봉 폴더 (시각 차이)")
    ap.add_argument("--start", default="2012-01-02", help="전체 기간 시작")
    ap.add_argument("--recent", default="2017-01-01", help="최근 기간 시작")
    ap.add_argument("--end", default="2026-10-16", help="마지막 날짜")
    a = ap.parse_args(argv)
    nets: Dict[str, pd.Series] = {}
    passed: List[str] = []
    for code, cand in CANDIDATES.items():
        try:
            ohlc = load_ohlc(Path(a.daily_dir), code)
        except FileNotFoundError:
            print(f"{code} {cand.label}: 파일 없음 - 건너뜀")
            continue
        ohlc = ohlc[(ohlc.index >= pd.Timestamp(a.start)) & (ohlc.index <= pd.Timestamp(a.end))]
        r = night_returns(ohlc)
        net = net_returns(r, cand.spread_pct, cand.taxed)
        nets[code] = net
        ok = passes(net, a.recent)
        if ok:
            passed.append(code)
        recent = net[net.index >= pd.Timestamp(a.recent)]
        ys = yearly_sums(net)
        weekend = net[net.index.to_series().diff().dt.days.fillna(1).to_numpy() >= 3]
        intraday = ohlc["close"] / ohlc["open"] - 1
        hold = ohlc["close"].pct_change().dropna()
        flt = ma_filtered(net, ohlc)
        print(f"\n== {code} {cand.label} ({'과세' if cand.taxed else '비과세'}, 비용 {COMMISSION_PCT + cand.spread_pct:.2f}%) "
              f"{net.index[0].date() if len(net) else '-'} ~ {net.index[-1].date() if len(net) else '-'}, 밤 {len(net)}")
        print(f"  평균 순수익: 전체 {net.mean() * 100:+.4f}% / {a.recent}~ {recent.mean() * 100:+.4f}%  "
              f"플러스 해 {int((ys > 0).sum())}/{len(ys)}  → {'통과' if ok else '탈락'}")
        print(f"  연복리 {_pct(cagr(net))}  최대 낙폭 {max_drawdown(net):.1f}%  최악의 밤 {_pct(net.min())}  "
              f"금→월 평균 {weekend.mean() * 100:+.4f}% ({len(weekend)}밤)  낙폭 15% 정지 {halt_count(net)}번")
        print(f"  참고: 장중(시가→종가) 연복리 {_pct(cagr(intraday))}, 매수 보유 연복리 {_pct(cagr(hold))}, "
              f"120일선 변형 연복리 {_pct(cagr(flt))}·낙폭 {max_drawdown(flt):.1f}%")
        print("  연도별 합: " + ", ".join(f"{y} {v * 100:+.1f}%" for y, v in ys.items()))
    chosen = select(nets, passed)
    if chosen:
        start = max(nets[c].index[0] for c in passed)
        print(f"\n공통 기간 {start.date()}~ 연복리: " + ", ".join(
            f"{c} {_pct(cagr(nets[c][nets[c].index >= start]))}" for c in passed))
    print(f"\nselected: {chosen or 'none'}")
    t = minute_timing(Path(a.bars_dir), "069500")
    print(f"\n분봉 시각 차이 (069500, 밤 {t['nights']}): 종가→시가 평균 {t['close_open_mean'] * 100:+.4f}% "
          f"누적 {_pct(t['close_open_cum'])} / 15:15→09:05 평균 {t['bot_window_mean'] * 100:+.4f}% 누적 {_pct(t['bot_window_cum'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
