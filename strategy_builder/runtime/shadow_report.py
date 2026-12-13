"""
섀도(가상) 매매 집계 - logs/<env>/shadow-날짜.jsonl 을 변형(현재 설정·프리셋)별로 묶고 실제 체결과 나란히 둔다.

shadow 파일 1줄 = 가상 청산 1건 (main.record_shadow 가 기록):
    {"ts", "code", "name", "variant", "entry_ts", "exit_ts", "qty", "entry", "exit", "reason",
     "net_pct", "pnl", "mfe_pct", "mae_pct"}
실제 체결은 events 파일의 초단타 매도 이벤트(kind=order, side=SELL, ok=true)에서 읽는다.
대시보드 /api/shadow 와 일일 보고서가 쓴다. 파일이 없으면 빈 결과다.

막힌 매수 신호(events 의 '초단타 매수 신호 보류')는 같은 종목·같은 시각의 '현재 설정' 가상 거래와 짝지어
사유별로 '막지 않았다면' 손익을 근사한다(blocked_summary, 보고서용). 섀도는 계좌 쪽 확인(국면 검토·주문 상한·
뉴스 스탠스 등)을 거치지 않는 같은 엔진이라 그 짝이 막힌 신호의 가상 결과다.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .log_analysis import iter_jsonl
from .logfiles import resolve_log_dir

ACTUAL_KEY = "actual"
# main.SignalClient._note_buy_block 의 이벤트 "초단타 매수 신호 보류 <이름> <N>주 @ <가격>원 - <사유> (신호: <엔진 사유>)"
# (문구를 바꾸면 함께). 같은 종목·같은 사유는 main.BUY_BLOCK_NOTE_SEC(600초)에 한 번만 남는다
_RE_BLOCK = re.compile(r"^초단타 매수 신호 보류 (?P<name>.+?) (?P<qty>\d+)주 @ (?P<price>[\d,]+)원 - (?P<why>.+) \(신호: .*\)$")
BLOCK_MATCH_SEC = 3.0  # 막힌 신호와 섀도 진입 시각의 허용 차이 (같은 틱이면 0~1초)


def _num(row: Dict[str, Any], key: str) -> float:
    """row[key] 를 float 로 (없거나 숫자가 아니면 0)."""
    try:
        return float(row.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def _days(end: Optional[date], days: int) -> List[date]:
    """end(None 이면 오늘)까지 거슬러 days 일(1 미만이면 1)의 날짜, 오래된 순."""
    end = end or date.today()
    return [end - timedelta(days=i) for i in range(max(1, days) - 1, -1, -1)]


def _new_bucket() -> Dict[str, Any]:
    """변형 1개의 누적값 초기 상태."""
    return {"trades": 0, "wins": 0, "pnl": 0.0, "net": 0.0, "mfe": 0.0, "mae": 0.0, "mfe_n": 0,
            "codes": set(), "reasons": Counter()}


def _add(b: Dict[str, Any], row: Dict[str, Any]) -> None:
    """청산 1건을 누적한다 (숫자가 아닌 값은 0 으로)."""
    net = _num(row, "net_pct")
    b["trades"] += 1
    b["wins"] += net > 0
    b["pnl"] += _num(row, "pnl")
    b["net"] += net
    if row.get("mfe_pct") is not None:
        b["mfe"] += _num(row, "mfe_pct")
        b["mae"] += _num(row, "mae_pct")
        b["mfe_n"] += 1
    if row.get("code"):
        b["codes"].add(str(row["code"]))
    reason = str(row.get("reason") or "").split()
    b["reasons"][reason[0] if reason else "?"] += 1


def _finish(key: str, b: Dict[str, Any], label: str) -> Dict[str, Any]:
    """누적값 → 응답 행 (승률·평균은 반올림)."""
    n = b["trades"]
    return {
        "key": key, "label": label, "trades": n,
        "win_rate": round(b["wins"] / n * 100, 1) if n else 0.0,
        "total_pnl": round(b["pnl"]),
        "avg_net_pct": round(b["net"] / n, 4) if n else 0.0,
        "avg_mfe_pct": round(b["mfe"] / b["mfe_n"], 4) if b["mfe_n"] else None,
        "avg_mae_pct": round(b["mae"] / b["mfe_n"], 4) if b["mfe_n"] else None,
        "codes": sorted(b["codes"]),
        "reasons": dict(b["reasons"].most_common()),
    }


def _is_actual_sell(ev: Dict[str, Any]) -> bool:
    """초단타 실제 매도 체결 이벤트인지 (손익 필드가 있는 order 이벤트)."""
    return ev.get("kind") == "order" and ev.get("side") == "SELL" and ev.get("ok") is True and "pnl" in ev


def _actual_row(ev: Dict[str, Any]) -> Dict[str, Any]:
    """매도 이벤트 → 집계용 행 (사유는 메시지의 ' - ' 뒤)."""
    msg = str(ev.get("message") or "")
    return {"code": ev.get("code"), "pnl": ev.get("pnl"), "net_pct": ev.get("net_pct"),
            "mfe_pct": ev.get("mfe_pct"), "mae_pct": ev.get("mae_pct"),
            "reason": msg.rsplit(" - ", 1)[-1] if " - " in msg else ""}


def shadow_summary(log_dir: Optional[str | Path] = None, days: int = 1, end: Optional[date] = None,
                   labels: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """기간 안의 가상 청산을 변형별로, 실제 매도 체결을 한 행으로 집계한다.

    Args:
        log_dir: 로그 폴더 (None 이면 resolve_log_dir 규칙).
        days: 오늘(end)부터 거슬러 올라갈 일수 (1 미만이면 1).
        end: 마지막 날짜 (None 이면 오늘).
        labels: 변형 key → 표시 이름 (None 이면 presets.variant_label).

    Returns:
        {"period": {start, end, days}, "variants": [행, ...](가상 손익 큰 순), "actual": 행,
        "shadow_days": 섀도 파일이 있는 날 수}. 행은 key·label·trades·win_rate·total_pnl·avg_net_pct·
        avg_mfe_pct·avg_mae_pct·codes·reasons.
    """
    from .presets import variant_label

    root = resolve_log_dir(log_dir)
    ds = _days(end, days)
    n = len(ds)
    shadow_paths = [root / f"shadow-{d.isoformat()}.jsonl" for d in ds]
    event_paths = [root / f"events-{d.isoformat()}.jsonl" for d in ds]

    buckets: Dict[str, Dict[str, Any]] = {}
    for row in iter_jsonl(shadow_paths):
        key = str(row.get("variant") or "?")
        _add(buckets.setdefault(key, _new_bucket()), row)
    actual = _new_bucket()
    for ev in iter_jsonl(event_paths):
        if _is_actual_sell(ev):
            _add(actual, _actual_row(ev))

    name = labels.get if labels else None
    rows = [_finish(k, b, (name(k) if name else None) or variant_label(k)) for k, b in buckets.items()]
    rows.sort(key=lambda r: -r["total_pnl"])
    return {
        "period": {"start": ds[0].isoformat(), "end": ds[-1].isoformat(), "days": n},
        "variants": rows,
        "actual": _finish(ACTUAL_KEY, actual, "실제 체결"),
        "shadow_days": sum(p.exists() for p in shadow_paths),
    }


def render_shadow_markdown(s: Dict[str, Any]) -> List[str]:
    """shadow_summary 결과 → 보고서용 마크다운 줄 (가상 거래가 없으면 빈 목록).

    Args:
        s: shadow_summary 결과.

    Returns:
        "## 프리셋 가상 비교" 절의 줄 목록.
    """
    if not s["variants"]:
        return []

    def pct(v: Optional[float]) -> str:
        """None 이면 '-', 아니면 부호 있는 % 두 자리."""
        return "-" if v is None else f"{v:+.2f}%"

    lines = ["", "## 프리셋 가상 비교 (섀도 매매)", "",
             "같은 실시간 틱에 프리셋별 엔진을 붙인 가상 체결(매수 매도1·매도 매수1, 계좌 안전장치 제외)입니다.", "",
             "| 변형 | 거래 | 승률 | 손익 | 평균 순수익 | 평균 MFE / MAE | 청산 사유 |", "|---|---:|---:|---:|---:|---|---|"]
    for r in [*s["variants"], s["actual"]]:
        reasons = ", ".join(f"{k} {v}" for k, v in list(r["reasons"].items())[:4]) or "-"
        lines.append(f"| {r['label']} | {r['trades']} | {r['win_rate']:.0f}% | {r['total_pnl']:+,}원 | "
                     f"{r['avg_net_pct']:+.3f}% | {pct(r['avg_mfe_pct'])} / {pct(r['avg_mae_pct'])} | {reasons} |")
    return lines


# ---- 막힌 매수 신호 ↔ 섀도 '현재 설정' --------------------------------------------------------------


def _block_reason(why: str) -> str:
    """보류 사유 → 묶을 이름. 앞의 수량("1주 가격이 …")과 그날 손실액("… (오늘 -1,234원)")은 뺀다."""
    return re.sub(r" \(오늘 [^)]*\)$", "", re.sub(r"^\d+주 ", "", why.strip()))


def _epoch(value: Any) -> Optional[float]:
    """ISO 시각 문자열 → epoch 초 (형식이 아니면 None)."""
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return None


def blocked_summary(log_dir: Optional[str | Path] = None, days: int = 1,
                    end: Optional[date] = None) -> Dict[str, Any]:
    """막힌 매수 신호를 같은 종목·±BLOCK_MATCH_SEC 초 안에 진입한 섀도 '현재 설정' 거래와 짝지어 사유별로 센다.

    신호를 시각 순으로 보며 가장 가까운 남은 거래 하나를 짝으로 가져간다(거래 하나는 한 번만). 섀도는 막힌 뒤
    대기 동안에도 거래하고 같은 사유는 종목마다 10분에 한 번만 기록되므로, 짝은 막힌 몫의 일부다.

    Args:
        log_dir: 로그 폴더 (None 이면 resolve_log_dir 규칙).
        days: 오늘(end)부터 거슬러 올라갈 일수 (1 미만이면 1).
        end: 마지막 날짜 (None 이면 오늘).

    Returns:
        {"period", "signals", "matched", "wins"(짝 중 순수익 > 0), "pnl"(짝 손익 합, 원), "shadow_trades"(섀도 현재
        설정 거래 수), "reasons": [{reason, signals, matched, wins, pnl, codes: [{code, name, signals, matched, pnl}]}]}.
        사유는 신호 많은 순(같으면 처음 나온 순), 종목은 처음 나온 순.
    """
    from .presets import SHADOW_CURRENT

    root = resolve_log_dir(log_dir)
    ds = _days(end, days)
    blocks: List[Tuple[Optional[float], str, str, str]] = []
    for ev in iter_jsonl([root / f"events-{d.isoformat()}.jsonl" for d in ds]):
        m = _RE_BLOCK.match(str(ev.get("message") or "")) if ev.get("kind") == "signal" else None
        if m:
            blocks.append((_epoch(ev.get("ts")), str(ev.get("code") or ""), m.group("name"), _block_reason(m.group("why"))))
    trades = [row for row in iter_jsonl([root / f"shadow-{d.isoformat()}.jsonl" for d in ds])
              if row.get("variant") == SHADOW_CURRENT]
    by_code: Dict[str, List[Tuple[float, Dict[str, Any]]]] = defaultdict(list)
    for row in trades:
        t = _epoch(row.get("entry_ts"))
        if t is not None:
            by_code[str(row.get("code") or "")].append((t, row))

    reasons: Dict[str, Dict[str, Any]] = {}
    blocks.sort(key=lambda b: (b[0] is None, b[0] or 0.0))
    for ts, code, name, reason in blocks:
        r = reasons.setdefault(reason, {"reason": reason, "signals": 0, "matched": 0, "wins": 0, "pnl": 0.0, "codes": {}})
        c = r["codes"].setdefault(code, {"code": code, "name": name, "signals": 0, "matched": 0, "pnl": 0.0})
        r["signals"] += 1
        c["signals"] += 1
        near = [x for x in by_code.get(code, []) if ts is not None and abs(x[0] - ts) <= BLOCK_MATCH_SEC]
        if not near:
            continue
        t0 = ts  # near 가 비지 않았으면 ts 는 None 이 아니다
        hit = min(near, key=lambda x: abs(x[0] - t0) if t0 is not None else 0.0)
        by_code[code].remove(hit)
        pnl = _num(hit[1], "pnl")
        r["matched"] += 1
        c["matched"] += 1
        r["wins"] += _num(hit[1], "net_pct") > 0
        r["pnl"] += pnl
        c["pnl"] += pnl

    rows = sorted(reasons.values(), key=lambda r: -r["signals"])  # 안정 정렬 - 같으면 처음 나온 순
    total_pnl = sum(r["pnl"] for r in rows)
    for r in rows:
        r["pnl"] = round(r["pnl"])
        r["codes"] = [{**c, "pnl": round(c["pnl"])} for c in r["codes"].values()]
    return {
        "period": {"start": ds[0].isoformat(), "end": ds[-1].isoformat(), "days": len(ds)},
        "signals": len(blocks), "matched": sum(r["matched"] for r in rows), "wins": sum(r["wins"] for r in rows),
        "pnl": round(total_pnl), "shadow_trades": len(trades), "reasons": rows,
    }


def render_blocked_markdown(b: Dict[str, Any]) -> List[str]:
    """blocked_summary 결과 → 보고서용 마크다운 줄 (막힌 신호가 없으면 빈 목록).

    Args:
        b: blocked_summary 결과.

    Returns:
        "## 매수 보류 신호 (섀도 대조)" 절의 줄 목록.
    """
    if not b["signals"]:
        return []
    lines = ["", "## 매수 보류 신호 (섀도 대조)", "",
             f"막힌 매수 신호를 같은 종목·{BLOCK_MATCH_SEC:.0f}초 안에 진입한 섀도 '현재 설정(가상)' 거래와 맞춘 결과입니다. "
             "섀도는 국면 검토·주문 상한·뉴스 스탠스 같은 계좌 쪽 확인을 거치지 않아 '막지 않았다면'의 근사입니다. "
             "같은 사유는 종목마다 10분에 한 번만 기록되고 막힌 뒤 대기 동안에도 섀도는 거래하므로, 짝은 막힌 몫의 일부입니다.", "",
             "| 보류 사유 | 신호 | 섀도 짝 | 짝 중 이익 | 섀도 손익 | 종목 (짝/신호 · 손익) |", "|---|---:|---:|---:|---:|---|"]
    for r in b["reasons"]:
        codes = ", ".join(f"{c['name']} {c['matched']}/{c['signals']}" + (f" {c['pnl']:+,}원" if c["matched"] else "")
                          for c in r["codes"])
        lines.append(f"| {r['reason'].replace('|', '/')} | {r['signals']} | {r['matched']} | {r['wins']} | "
                     f"{r['pnl']:+,}원 | {codes} |")
    lines += [f"| 합계 | {b['signals']} | {b['matched']} | {b['wins']} | {b['pnl']:+,}원 | |", "",
              f"- 섀도 현재 설정 거래 {b['shadow_trades']}건 중 보류 신호와 짝 {b['matched']}건 "
              "(나머지는 실제 체결과 같은 거래이거나 기록되지 않은 보류)"]
    return lines
