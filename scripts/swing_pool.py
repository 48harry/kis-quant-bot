"""
스윙 연구 - 업종 ETF 후보 풀과 선택 (스펙 docs/superpowers/specs/2026-11-16-swing-research-design.md §2-3)

    python scripts/swing_pool.py master                 # KIS 종목 마스터 내려받기 (외부 파일 - 사용자 허락 뒤)
    python scripts/swing_pool.py pool                   # 풀 사유 표 + 일봉을 받아야 할 종목
    python scripts/swing_pool.py select                 # 풀에서 2020 평균 거래대금 상위 6개

KIS API 호출 없음. 일봉은 scripts/fetch_daily.py 로 따로 받는다. 출력은 종목 수·사유·날짜·2020 거래대금뿐이다
(판정 구간 가격·수익을 내지 않는다).
"""

from __future__ import annotations

import argparse
import io
import re
import sys
import urllib.request
import zipfile
from pathlib import Path
from typing import List, Optional, Sequence

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402

from strategy_builder.runtime.universe import EXCLUDED_NAME_PATTERN  # noqa: E402

MASTER_URL = "https://new.real.download.dws.co.kr/common/master/kospi_code.mst.zip"
PART2_LEN = 228  # 마스터 한 줄의 뒤쪽 고정 폭 부분 (앞 2자 = 그룹 코드: ST 주식, EF ETF 등)
LISTED_BY = "2011-06-30"  # 상장일 상한 (2012 개발 시작 전 120거래일 준비 자료)
STILL_LISTED_ON = "2026-10-16"  # 이날까지 상장 유지 (판정 구간 끝)
PREFILTER_MAX_CODE = "150000"  # 코드는 상장 순으로 매겨진다 (143850 이 2011-07-18 상장) - 이 이상은 받지 않는다
TOP_N = 6
VALUE_START, VALUE_END = "2020-01-02", "2020-12-30"  # 거래대금 순위 구간 (개발 구간 안)
BROAD_NAMES = frozenset({"200", "200TR", "코스피", "KOSPI", "코스피100", "코스피50", "KRX300", "KRX100", "KTOP30",
                         "MSCI Korea", "MSCI KOREA"})  # 브랜드를 뗀 이름이 이것이면 시장 전체 (069500 하나로 대표)
INV_FUT_PATTERN = re.compile(r"인버스|선물")
CHECK_GROUPS = {"069500": "EF", "114800": "EF", "005930": "ST"}  # part2 위치 가정 검증용
DEFAULT_MASTER = ROOT / "logs" / "research" / "swing-master.csv"
DEFAULT_POOL = ROOT / "logs" / "research" / "swing-pool.csv"
DEFAULT_SELECT = ROOT / "logs" / "research" / "swing-select.csv"
DEFAULT_DAILY = ROOT / "logs" / "daily"


def parse_master(content: bytes) -> pd.DataFrame:
    """KIS 코스피 종목 마스터(mst) → 종목 표.

    Args:
        content: mst 파일 바이트 (cp949, 줄 = 앞부분 + 뒤 PART2_LEN 바이트 고정 폭).

    Returns:
        열 code(6자리)·name·group(그룹 코드 2자) DataFrame. 짧은 줄·숫자가 아닌 코드는 건너뛴다.
    """
    rows = []
    for raw in content.split(b"\n"):
        line = raw.rstrip(b"\r")
        if len(line) <= PART2_LEN + 21:
            continue
        part1, part2 = line[:-PART2_LEN], line[-PART2_LEN:]
        code = part1[0:9].decode("ascii", errors="ignore").strip()[-6:]
        name = part1[21:].decode("cp949", errors="ignore").strip()
        group = part2[0:2].decode("ascii", errors="ignore").strip()
        if len(code) == 6 and code.isdigit() and name:
            rows.append({"code": code, "name": name, "group": group})
    return pd.DataFrame(rows, columns=["code", "name", "group"])


def _reason(code: str, name: str) -> str:
    """ETF 한 종목이 풀에서 빠지는 첫 사유 ('' = 풀)."""
    if code >= PREFILTER_MAX_CODE:
        return "code_prefilter"
    if EXCLUDED_NAME_PATTERN.search(name):
        return "excluded_name"
    if INV_FUT_PATTERN.search(name):
        return "inverse_or_futures"
    parts = name.split(maxsplit=1)
    if len(parts) == 2 and parts[1] in BROAD_NAMES:
        return "broad_market"
    return ""


def classify(master: pd.DataFrame) -> pd.DataFrame:
    """마스터의 ETF(그룹 EF)마다 풀 사유를 매긴다.

    Args:
        master: parse_master 결과 (code·name·group).

    Returns:
        그룹 EF 행만, 열 code·name·reason ('' = 풀).
    """
    ef = master[master["group"] == "EF"]
    return pd.DataFrame({"code": ef["code"].tolist(), "name": ef["name"].tolist(),
                         "reason": [_reason(c, n) for c, n in zip(ef["code"], ef["name"], strict=True)]},
                        columns=["code", "name", "reason"])


def _read_daily(daily_dir: Path, code: str) -> Optional[pd.DataFrame]:
    """<코드>.csv 일봉 (날짜 인덱스, 파일이 없으면 None)."""
    path = Path(daily_dir) / f"{code}.csv"
    if not path.exists():
        return None
    d = pd.read_csv(path, dtype={"date": str})
    d.index = pd.to_datetime(d["date"], format="%Y%m%d")
    return d


def listing_check(daily_dir: Path, codes: Sequence[str]) -> pd.DataFrame:
    """받은 일봉의 첫·마지막 날로 상장 조건을 본다.

    Args:
        daily_dir: <코드>.csv 폴더.
        codes: 볼 종목.

    Returns:
        열 code·first·last(YYYY-MM-DD)·rows·reason ('' = 통과, no_daily / listed_after / not_listed_on).
    """
    rows = []
    for c in codes:
        d = _read_daily(daily_dir, c)
        if d is None or d.empty:
            rows.append({"code": c, "first": "", "last": "", "rows": 0, "reason": "no_daily"})
            continue
        first, last = d.index.min(), d.index.max()
        if first > pd.Timestamp(LISTED_BY):
            reason = "listed_after"
        elif last < pd.Timestamp(STILL_LISTED_ON):
            reason = "not_listed_on"
        else:
            reason = ""
        rows.append({"code": c, "first": f"{first:%Y-%m-%d}", "last": f"{last:%Y-%m-%d}", "rows": len(d),
                     "reason": reason})
    return pd.DataFrame(rows, columns=["code", "first", "last", "rows", "reason"])


def select_top(daily_dir: Path, codes: Sequence[str], n: int = TOP_N) -> pd.DataFrame:
    """2020-01-02 ~ 2020-12-30 하루 평균 거래대금(종가 × 거래량) 상위 n 개.

    Args:
        daily_dir: <코드>.csv 폴더.
        codes: 후보 (풀).
        n: 고를 수.

    Returns:
        열 code·avg_value·rank, 거래대금 내림차순(동률은 코드 오름차순). 그 구간 자료가 없는 종목은 빠진다.
    """
    vals = []
    for c in codes:
        d = _read_daily(daily_dir, c)
        if d is None:
            continue
        w = d[(d.index >= pd.Timestamp(VALUE_START)) & (d.index <= pd.Timestamp(VALUE_END))]
        if w.empty:
            continue
        vals.append((c, float((w["close"] * w["volume"]).mean())))
    vals.sort(key=lambda x: (-x[1], x[0]))
    return pd.DataFrame([{"code": c, "avg_value": v, "rank": i + 1} for i, (c, v) in enumerate(vals[:n])],
                        columns=["code", "avg_value", "rank"])


def _cmd_master(out: Path) -> int:
    """마스터를 내려받아 검증 뒤 CSV 로 저장한다 (0 성공, 2 그룹 코드 위치 가정이 틀림)."""
    with urllib.request.urlopen(MASTER_URL, timeout=60) as resp:
        data = resp.read()
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        content = zf.read(next(n for n in zf.namelist() if n.endswith(".mst")))
    df = parse_master(content)
    got = dict(zip(df["code"], df["group"], strict=True))
    bad = {c: got.get(c) for c, g in CHECK_GROUPS.items() if got.get(c) != g}
    if bad:
        print(f"그룹 코드 확인 실패 (기대 {CHECK_GROUPS}, 받은 값 {bad}) - 마스터 형식 가정이 틀려 저장하지 않음")
        return 2
    out.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(out, index=False, encoding="utf-8")
    print(f"마스터 {len(df)}종목 저장: {out} (그룹별 {df['group'].value_counts().to_dict()})")
    return 0


def _cmd_pool(master_path: Path, daily_dir: Path, out: Path) -> int:
    """풀 사유 표를 만들고, 일봉이 없는 풀 종목을 알린다."""
    table = classify(pd.read_csv(master_path, dtype=str, keep_default_na=False))
    lc = listing_check(daily_dir, table.loc[table["reason"] == "", "code"].tolist()).set_index("code")
    for col in ("first", "last", "rows"):
        table[col] = [lc[col].get(c, "") for c in table["code"]]
    table["reason"] = [lc["reason"].get(c, r) if r == "" else r for c, r in zip(table["code"], table["reason"], strict=True)]
    out.parent.mkdir(parents=True, exist_ok=True)
    table.to_csv(out, index=False, encoding="utf-8")
    print(f"ETF {len(table)}종목 사유별: {table['reason'].replace('', '(풀)').value_counts().to_dict()} → {out}")
    for _, r in table[table["reason"] == ""].iterrows():
        print(f"  풀 {r['code']} {r['name']} {r['first']}~{r['last']} {r['rows']}행")
    missing = table.loc[table["reason"] == "no_daily", "code"].tolist()
    if missing:
        print(f"일봉을 받아야 할 종목 {len(missing)}개: {' '.join(missing)}")
    return 0


def _cmd_select(pool_path: Path, daily_dir: Path, out: Path) -> int:
    """풀(사유 '')에서 2020 평균 거래대금 상위 TOP_N 을 고른다."""
    pool = pd.read_csv(pool_path, dtype=str, keep_default_na=False)
    names = dict(zip(pool["code"], pool["name"], strict=True))
    codes = pool.loc[pool["reason"] == "", "code"].tolist()
    top = select_top(daily_dir, codes)
    out.parent.mkdir(parents=True, exist_ok=True)
    top.to_csv(out, index=False, encoding="utf-8")
    print(f"풀 {len(codes)}종목 중 2020 평균 거래대금 상위 {len(top)}개 → {out}")
    for _, r in top.iterrows():
        print(f"  {r['rank']}. {r['code']} {names.get(r['code'], '')} 하루 평균 거래대금 {r['avg_value']:,.0f}원")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    """CLI 진입점: master / pool / select.

    Args:
        argv: 명령줄 인자 (None 이면 sys.argv).

    Returns:
        종료 코드 (0 성공, 2 마스터 형식 확인 실패).
    """
    ap = argparse.ArgumentParser(description="스윙 연구 업종 ETF 후보 풀·선택 (KIS 호출 없음)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("master", help="KIS 종목 마스터 내려받기 (외부 파일)")
    m.add_argument("--out", default=str(DEFAULT_MASTER))
    p = sub.add_parser("pool", help="풀 사유 표")
    p.add_argument("--master", default=str(DEFAULT_MASTER))
    p.add_argument("--daily", default=str(DEFAULT_DAILY))
    p.add_argument("--out", default=str(DEFAULT_POOL))
    s = sub.add_parser("select", help="2020 거래대금 상위 고르기")
    s.add_argument("--pool", default=str(DEFAULT_POOL))
    s.add_argument("--daily", default=str(DEFAULT_DAILY))
    s.add_argument("--out", default=str(DEFAULT_SELECT))
    a = ap.parse_args(argv)
    if a.cmd == "master":
        return _cmd_master(Path(a.out))
    if a.cmd == "pool":
        return _cmd_pool(Path(a.master), Path(a.daily), Path(a.out))
    return _cmd_select(Path(a.pool), Path(a.daily), Path(a.out))


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
