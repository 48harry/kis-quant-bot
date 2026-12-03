"""
실제 체결 대조 - logs/<env>/fills-날짜.jsonl(장 마감 때 받은 KIS 체결 내역)과 봇 추정 손익을 종목별로 나란히 둔다.

봇의 손익은 '체결 확인 시점 시세'와 설정 수수료로 낸 추정치다 - 시장가 체결가 차이·부분 체결·수동 매매를 모른다.

fills 파일 (main 이 세션 종료 때 `write_fills` 로 통째로 다시 쓴다, 하루치 전체):
    {"kind": "fill", "date", "time"(주문 시각), "order_no", "side"(BUY/SELL), "code", "name", "qty", "price"(체결 평균가),
     "amount", ...}
    {"kind": "summary", "date", "fees_est"(KIS 추정 수수료·세금 합계), "ccld_amt"}

- 실제 손익: 종목별 FIFO - 먼저 산 묶음부터 매도에 맞춰 (매도가 - 매수가) × 수량. 기간 앞 LOOKBACK_DAYS 일의 fills
  파일로 이월 묶음을 채운다(전날 산 것을 오늘 판 경우). 매수 기록이 없는 매도는 손익에서 빼고 수량만 알린다.
- 수수료·세금: 그날 KIS 추정 합계를 종목별 거래대금 비율로 나눈다 (종목별 값은 주지 않는다).
- 봇 추정: events 의 초단타 매도 이벤트 pnl (shadow_report 와 같은 기준).
- 오버나잇 종목(기간·이월 날의 overnight-날짜.jsonl 에 나온 종목)은 행·추정·건수에서 빼고 `excluded` 로 알린다 - 전날 산
  것을 아침에 파는 매매라 초단타 대조와 섞지 않고 보고서 '오버나잇' 절(`overnight_report`)에서 따로 본다. 수수료 몫은 그날
  전체 거래대금 기준 그대로(오버나잇 몫을 초단타 종목에 얹지 않게).
"""

from __future__ import annotations

import json
import logging
import os
from collections import defaultdict, deque
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Set, Tuple

from .log_analysis import iter_jsonl
from .logfiles import resolve_log_dir

logger = logging.getLogger(__name__)

LOOKBACK_DAYS = 10  # 이월 매수 묶음을 찾을 기간 앞 일수


def fills_path(root: Path, day: date) -> Path:
    """그날 체결 내역 파일 경로 (root/fills-YYYY-MM-DD.jsonl)."""
    return root / f"fills-{day.isoformat()}.jsonl"


def write_fills(log_dir: Optional[str | Path], day: date, fills: List[Dict[str, Any]], summary: Dict[str, Any]) -> Path:
    """하루치 체결 내역을 통째로 다시 쓴다 (임시 파일 → 이름 바꾸기, 같은 날 다시 받으면 덮어씀).

    Args:
        log_dir: 로그 폴더 (None 이면 resolve_log_dir 규칙).
        day: 날짜.
        fills: data_fetcher.get_daily_fills 의 fills.
        summary: 같은 조회의 summary.

    Returns:
        쓴 파일 경로.

    Raises:
        OSError: 폴더 생성·쓰기 실패.
    """
    root = resolve_log_dir(log_dir)
    root.mkdir(parents=True, exist_ok=True)
    path = fills_path(root, day)
    tmp = path.with_name(path.name + ".tmp")
    lines = [{"kind": "fill", **f} for f in fills] + [{"kind": "summary", "date": day.isoformat(), **summary}]
    tmp.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines), encoding="utf-8")
    os.replace(tmp, path)
    return path


def record_fills(env_dv: str, fetch: Callable[[str, date], Optional[Dict[str, Any]]],
                 day: Optional[date] = None) -> bool:
    """그날 실제 체결 내역을 받아 fills 파일로 남긴다 (main.close_of_day - 장 마감·킬 스위치 세션 종료 때).

    봇 손익은 체결 확인 시점 시세로 낸 추정치라, 보고서가 실제 체결가와 대조할 근거를 남긴다.

    Args:
        env_dv: 환경 구분.
        fetch: 체결 내역 조회 함수 (data_fetcher.get_daily_fills - 이 모듈이 KIS 계층을 import 하지 않게 받는다).
        day: 날짜 (None 이면 오늘).

    Returns:
        기록했으면 True. 조회·쓰기 실패는 경고만 남기고 False.
    """
    day = day or date.today()
    got = fetch(env_dv, day)
    if got is None:
        logger.warning("체결 내역을 받지 못했습니다 - 보고서의 실제 체결 대조가 빠집니다 (%s)", day)
        return False
    try:
        path = write_fills(None, day, got["fills"], got["summary"])
    except OSError as e:
        logger.warning("체결 내역 파일을 쓰지 못했습니다: %s", e)
        return False
    logger.info("체결 내역 %d건 기록: %s", len(got["fills"]), path.name)
    return True


def _read_day(root: Path, day: date) -> Optional[Tuple[List[Dict[str, Any]], float]]:
    """그날 fills 파일 → (체결 목록 시각순, KIS 추정 수수료·세금). 파일이 없으면 None."""
    path = fills_path(root, day)
    if not path.exists():
        return None
    fills: List[Dict[str, Any]] = []
    fees = 0.0
    for row in iter_jsonl([path]):
        if row.get("kind") == "summary":
            fees = _num(row.get("fees_est"))
        elif row.get("kind") == "fill" and _num(row.get("qty")) > 0:
            fills.append(row)
    fills.sort(key=lambda f: (str(f.get("time") or ""), str(f.get("order_no") or "")))
    return fills, fees


def _num(v: Any) -> float:
    """숫자로 (없거나 숫자가 아니면 0)."""
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def overnight_codes(root: Path, days: Iterable[date]) -> Set[str]:
    """그 날들의 오버나잇 기록(overnight-날짜.jsonl)에 나온 종목 - 초단타 체결 대조에서 뺄 종목.

    주문·dry run 주문(code)과 아침 매도 계획·매수 계획(held·targets·asks 의 키) 줄을 본다.

    Args:
        root: 로그 폴더.
        days: 날짜들 (파일이 없는 날은 건너뜀).

    Returns:
        종목 코드 집합.
    """
    codes: Set[str] = set()
    for row in iter_jsonl([root / f"overnight-{d.isoformat()}.jsonl" for d in days]):
        kind = row.get("kind")
        if kind in ("order", "dry_order"):
            found = [row.get("code")]
        elif kind in ("sell_plan", "buy_plan"):
            found = [c for k in ("held", "targets", "asks") if isinstance(row.get(k), dict) for c in row[k]]
        else:
            continue
        codes.update(c for c in found if isinstance(c, str) and c)
    return codes


def day_totals(root: Path, day: date, codes: Set[str]) -> Optional[Dict[str, Dict[str, Any]]]:
    """그날 fills 파일에서 종목별 실제 매수·매도 수량·금액 (보고서 '오버나잇' 절).

    Args:
        root: 로그 폴더.
        day: 날짜.
        codes: 볼 종목.

    Returns:
        {코드: {name, buy_qty, buy_amount, sell_qty, sell_amount}} (codes 중 체결이 있는 종목만), 파일이 없으면 None.
    """
    got = _read_day(root, day)
    if got is None:
        return None
    out: Dict[str, Dict[str, Any]] = {}
    for f in got[0]:
        code = str(f.get("code") or "?")
        if code not in codes:
            continue
        r = out.setdefault(code, {"name": str(f.get("name") or code), "buy_qty": 0, "buy_amount": 0,
                                  "sell_qty": 0, "sell_amount": 0})
        side = "buy" if f.get("side") == "BUY" else "sell"  # fills_summary 와 같게 BUY 가 아니면 매도
        r[f"{side}_qty"] += int(_num(f.get("qty")))
        r[f"{side}_amount"] += round(_num(f.get("amount")))
    return out


def _is_bot_sell(ev: Dict[str, Any]) -> bool:
    """봇 추정 손익이 있는 초단타 매도 체결 이벤트인지 (shadow_report 와 같은 기준)."""
    return ev.get("kind") == "order" and ev.get("side") == "SELL" and ev.get("ok") is True and "pnl" in ev


def _new_row(code: str, name: str) -> Dict[str, Any]:
    """종목 1개의 누적값."""
    return {"code": code, "name": name, "buy_qty": 0, "sell_qty": 0, "gross": 0.0, "fees": 0.0, "est": 0.0,
            "unmatched_sell_qty": 0}


def fills_summary(log_dir: Optional[str | Path] = None, days: int = 1, end: Optional[date] = None) -> Dict[str, Any]:
    """기간 안의 실제 체결 손익(FIFO, 추정 수수료 차감)과 봇 추정 손익을 종목별로 대조한다.

    Args:
        log_dir: 로그 폴더 (None 이면 resolve_log_dir 규칙).
        days: 오늘(end)부터 거슬러 올라갈 일수 (1 미만이면 1).
        end: 마지막 날짜 (None 이면 오늘).

    Returns:
        {"period": {start, end, days}, "by_code": [{code, name, buy_qty, sell_qty, gross, fees, net, est, diff,
        unmatched_sell_qty}](종목코드 순), "total": {gross, fees, net, est, diff}, "fill_days": fills 파일이 있는 날 수,
        "fill_count": 체결 건수, "missing_days": 봇 매도는 있는데 fills 파일이 없는 날, "unmatched_sell_qty",
        "excluded": 뺀 오버나잇 종목(코드 순)}. 금액은 원 단위 정수, net = gross - fees, diff = net - est.
    """
    root = resolve_log_dir(log_dir)
    end = end or date.today()
    n = max(1, days)
    ds = [end - timedelta(days=i) for i in range(n - 1, -1, -1)]
    lookback = [ds[0] - timedelta(days=i) for i in range(LOOKBACK_DAYS, 0, -1)]
    excluded = overnight_codes(root, [*lookback, *ds])
    lots: Dict[str, Deque[List[float]]] = defaultdict(deque)  # 종목 → [수량, 매수가] 묶음 (먼저 산 순)
    rows: Dict[str, Dict[str, Any]] = {}
    fill_days = fill_count = 0
    fill_dates = set()
    for d in [*lookback, *ds]:
        got = _read_day(root, d)
        if got is None:
            continue
        fills, fees = got
        day_amount = sum(_num(f.get("amount")) for f in fills)  # 수수료 몫은 오버나잇 종목까지 그날 전체 기준
        fills = [f for f in fills if str(f.get("code") or "?") not in excluded]
        in_period = d >= ds[0]
        if in_period:
            fill_days += 1
            fill_count += len(fills)
            fill_dates.add(d)
        for f in fills:
            code, qty, price = str(f.get("code") or "?"), int(_num(f.get("qty"))), _num(f.get("price"))
            row = rows.setdefault(code, _new_row(code, str(f.get("name") or code))) if in_period else None
            if f.get("side") == "BUY":
                lots[code].append([qty, price])
                if row is not None:
                    row["buy_qty"] += qty
            else:
                left, gross = qty, 0.0
                while left > 0 and lots[code]:
                    lot = lots[code][0]
                    m = min(left, int(lot[0]))
                    gross += (price - lot[1]) * m
                    lot[0] -= m
                    left -= m
                    if lot[0] <= 0:
                        lots[code].popleft()
                if row is not None:
                    row["sell_qty"] += qty
                    row["gross"] += gross
                    row["unmatched_sell_qty"] += left
            if row is not None and day_amount > 0:
                row["fees"] += fees * _num(f.get("amount")) / day_amount
    bot_sell_dates = set()
    for d in ds:
        for ev in iter_jsonl([root / f"events-{d.isoformat()}.jsonl"]):
            if _is_bot_sell(ev) and str(ev.get("code") or "?") not in excluded:
                bot_sell_dates.add(d)
                code = str(ev.get("code") or "?")
                rows.setdefault(code, _new_row(code, code))["est"] += _num(ev.get("pnl"))
    out = []
    for code in sorted(rows):
        r = rows[code]
        gross, fees, est = round(r["gross"]), round(r["fees"]), round(r["est"])
        out.append({**r, "gross": gross, "fees": fees, "net": gross - fees, "est": est, "diff": gross - fees - est})
    gross = round(sum(r["gross"] for r in rows.values()))
    fees = round(sum(r["fees"] for r in rows.values()))
    est = round(sum(r["est"] for r in rows.values()))
    return {
        "period": {"start": ds[0].isoformat(), "end": ds[-1].isoformat(), "days": n},
        "by_code": out,
        "total": {"gross": gross, "fees": fees, "net": gross - fees, "est": est, "diff": gross - fees - est},
        "fill_days": fill_days,
        "fill_count": fill_count,
        "missing_days": sorted(d.isoformat() for d in bot_sell_dates - fill_dates),
        "unmatched_sell_qty": sum(r["unmatched_sell_qty"] for r in rows.values()),
        "excluded": sorted(excluded),
    }


def _won(v: int, sign: bool = True) -> str:
    """원 단위 금액 문자열 (sign 이면 부호를 붙인다)."""
    return f"{v:+,}원" if sign else f"{v:,}원"


def render_fills_markdown(s: Dict[str, Any]) -> List[str]:
    """fills_summary 결과 → 보고서 '실제 체결 대조' 절의 줄 (체결·봇 매도·빠진 날이 모두 없으면 빈 목록).

    Args:
        s: fills_summary 결과.

    Returns:
        마크다운 줄 목록.
    """
    if not s["by_code"] and not s["missing_days"]:
        return []
    lines = ["", "## 실제 체결 대조 (KIS 체결 내역)", "",
             "봇 추정 손익(체결 확인 시점 시세·설정 수수료)과 KIS 실제 체결가(먼저 산 것부터 맞춤)를 비교합니다. "
             "수수료·세금은 KIS 추정 합계를 거래대금 비율로 나눈 값입니다.", "",
             "| 종목 | 매수 | 매도 | 실제 손익 | 수수료·세금 | 실제 순손익 | 봇 추정 | 차이 |",
             "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for r in s["by_code"]:
        name = f"{r['name']} {r['code']}" if r["name"] != r["code"] else r["code"]
        lines.append(f"| {name} | {r['buy_qty']}주 | {r['sell_qty']}주 | {_won(r['gross'])} | {_won(r['fees'], False)} | "
                     f"{_won(r['net'])} | {_won(r['est'])} | {_won(r['diff'])} |")
    t = s["total"]
    lines.append(f"| 합계 | | | {_won(t['gross'])} | {_won(t['fees'], False)} | {_won(t['net'])} | {_won(t['est'])} | "
                 f"{_won(t['diff'])} |")
    if s["unmatched_sell_qty"]:
        lines += ["", f"- 매수 기록이 없는 매도 {s['unmatched_sell_qty']}주는 손익에서 뺐습니다 "
                      f"(그 전에 산 날의 체결 내역이 없음)."]
    if s["missing_days"]:
        lines += ["", f"- 봇 매도는 있는데 체결 내역이 없는 날: {', '.join(s['missing_days'])} "
                      "(장 마감 때 봇이 돌지 않았거나 조회 실패)."]
    if s.get("excluded"):
        lines += ["", f"- 오버나잇 종목 {', '.join(s['excluded'])} - 이 표에서 빼고 보고서 '오버나잇' 절에서 따로 봅니다."]
    return lines


def close_summary_text(s: Dict[str, Any]) -> str:
    """장 마감 요약 한 줄 (이벤트·알림용).

    Args:
        s: fills_summary(days=1) 결과.

    Returns:
        "장 마감 체결 대조: 실제 손익 … / 봇 추정 … (차이 …) - 체결 N건[ · 매수 기록 없는 매도 N주 제외]".
    """
    t = s["total"]
    text = (f"장 마감 체결 대조: 실제 손익 {_won(t['net'])} (수수료·세금 추정 {_won(t['fees'], False)} 차감) / "
            f"봇 추정 {_won(t['est'])} (차이 {_won(t['diff'])}) - 체결 {s['fill_count']}건")
    if s["unmatched_sell_qty"]:
        text += f" · 매수 기록 없는 매도 {s['unmatched_sell_qty']}주 제외"
    return text
