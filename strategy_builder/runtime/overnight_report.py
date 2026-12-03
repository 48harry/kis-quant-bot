"""
오버나잇 일일 보고서 절 - logs/<env>/overnight-날짜.jsonl 의 아침 매도·15:12 매수·누적 손익·낙폭·정지·dry run 주문과 그날
fills-날짜.jsonl 의 오버나잇 종목 실제 체결을 마크다운으로.

하루 보고서를 쓸 때 `log_analysis.day_sections` 가 끝에 붙인다(세션 종료·`analyze_logs.py`·대시보드 모두 `write_report`,
자산배분 절과 같은 방식). 초단타 실제 체결 대조 표는 이 종목들을 빼므로(`fills_report.overnight_codes`) 오버나잇 체결은
여기서만 본다. 이름표는 `overnight_names` 에서 읽는다 - 실행기(`overnight`)를 import 하면 kis_auth 까지 딸려 온다.
"""

from __future__ import annotations

from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from .fills_report import day_totals, overnight_codes
from .log_analysis import iter_jsonl
from .overnight_names import OVERNIGHT_NAMES

FILLS_AT = time(15, 30)  # 장 마감(main.MARKET_CLOSE) - 세션 종료(main.close_of_day)가 그날 체결 내역 파일을 만든다


def _is_num(v: Any) -> bool:
    """bool 이 아닌 숫자인지 (깨진 기록은 글자로 그대로 보여 준다)."""
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _won(v: Any, sign: bool = False) -> str:
    """원 금액 (천 단위 쉼표, 소수 없음, sign 이면 부호) - 숫자가 아니면 그대로 글자로."""
    if not _is_num(v):
        return str(v)
    return f"{v:+,.0f}" if sign else f"{v:,.0f}"


def _pct(v: Any, spec: str = ".1f") -> str:
    """% 표기 - 숫자가 아니면 그대로 글자로."""
    return f"{v:{spec}}%" if _is_num(v) else str(v)


def _name(code: Any) -> Any:
    """종목명 (모르는 코드는 코드 그대로)."""
    return OVERNIGHT_NAMES.get(code, code)


def _desc(qty: Any) -> str:
    """{코드: 수량} → 'TIGER 200 10주, …' (0주는 빼고, 없으면 '없음', 깨진 값은 그대로 글자로)."""
    if not isinstance(qty, dict):
        return str(qty) if qty else "없음"
    return ", ".join(f"{_name(c)} {q}주" for c, q in qty.items() if q) or "없음"


def _note_lines(r: Dict[str, Any]) -> List[str]:
    """결과의 종목별 사유 (스프레드·주문 거부 등)."""
    notes = r.get("notes")
    if not isinstance(notes, dict):
        return []
    return [f"  - {_name(c)}: {why}" for c, why in notes.items()]


def _sell_lines(sells: List[Dict[str, Any]]) -> List[str]:
    """아침 매도 결과 - 판 시도(done·partial·dry_run)가 있으면 그것만, 없으면 '팔 것 없음' 한 줄 (세션을 다시 시작한 날)."""
    tried = [r for r in sells if r.get("status") != "none"]
    if not tried:
        return ["- 아침 매도: 팔 것 없음"] if sells else []
    lines = []
    for r in tried:
        status = r.get("status")
        if status == "dry_run":
            lines.append(f"- 아침 매도 [dry_run]: 계획 {_desc(r.get('held'))} (주문 없음)")
            continue
        line = (f"- 아침 매도 [{status}]: {_desc(r.get('sold'))} · {_won(r.get('proceeds'))}원 · "
                f"지난밤 {_won(r.get('pnl'), sign=True)}원")
        if r.get("left"):
            line += f" · 못 판 {_desc(r.get('left'))}"
        lines += [line, *_note_lines(r)]
    return lines


def _buy_lines(buys: List[Dict[str, Any]]) -> List[str]:
    """15:12 매수 결과 (정지로 끊긴 stopped 뒤 다시 산 날은 두 줄)."""
    lines = []
    for r in buys:
        status = r.get("status")
        line = f"- 매수 [{status}]: 예산 {_won(r.get('budget', 0))}원 · 목표 {_desc(r.get('targets'))}"
        if status == "dry_run":
            line += " (주문 없음)"
        elif status == "none":
            line += " (살 수 있는 주식 없음)"
        else:
            line += f" · 산 {_desc(r.get('bought'))} · {_won(r.get('cost', 0))}원"
            if r.get("left"):
                line += f" · 못 산 {_desc(r.get('left'))}"
        lines += [line, *_note_lines(r)]
    return lines


def _fill_lines(root: Path, day: date, codes: Set[str], ordered: bool, pending: bool) -> List[str]:
    """그날 KIS 체결 내역의 오버나잇 종목 매수·매도 표 (실제 주문도 체결도 없으면 빈 목록).

    체결 내역 파일은 세션 종료 때 생기므로, 아직 받을 때가 아닌 보고서(`pending` - 그날 장 마감 전에 다시 쓴 대시보드·점검
    보고서)면 파일이 없어도 실패가 아니라 '아직 없음'.
    """
    totals = day_totals(root, day, codes)
    if not totals:
        if not ordered:
            return []
        if totals is None:
            if pending:
                return ["- 실제 체결: 아직 체결 내역이 없습니다 (장 마감 전 보고서 - 세션 종료 때 받습니다)"]
            return ["- 실제 체결: 체결 내역 파일이 없습니다 (세션 종료 때 봇이 돌지 않았거나 조회 실패)"]
        return ["- 실제 체결: 오버나잇 종목 체결이 없습니다"]
    lines = ["- 실제 체결 (KIS 체결 내역 - 아침 매도·15:12 매수):", "",
             "| 종목 | 매수 | 매수 금액 | 매도 | 매도 금액 |", "|---|---:|---:|---:|---:|"]
    for code in sorted(totals):
        t = totals[code]
        lines.append(f"| {OVERNIGHT_NAMES.get(code) or t['name']} {code} | {t['buy_qty']}주 | {t['buy_amount']:,}원 | "
                     f"{t['sell_qty']}주 | {t['sell_amount']:,}원 |")
    return lines


def overnight_section(log_dir: Path, day: date, now: Optional[datetime] = None,
                      session_end: bool = False) -> Optional[str]:
    """그날 오버나잇 기록을 보고서 절로 만든다.

    Args:
        log_dir: 로그 폴더 (logs/<env>).
        day: 날짜.
        now: 지금 시각 (None 이면 현재) - 장 마감 전 보고서인지 가른다.
        session_end: 세션 종료 보고서면 True - 체결 내역 조회를 한 뒤라(킬 스위치로 15:30 전에 끝난 날도) 파일이 없으면
            시각과 상관없이 조회 실패로 적는다.

    Returns:
        "## 오버나잇" 으로 시작하는 마크다운, 기록 파일이 없으면 None.
    """
    root = Path(log_dir)
    path = root / f"overnight-{day.isoformat()}.jsonl"
    if not path.exists():
        return None
    rows = list(iter_jsonl([path]))

    def of(kind: str) -> List[Dict[str, Any]]:
        """그 종류의 줄 (기록 순서)."""
        return [r for r in rows if r.get("kind") == kind]

    results, orders, dry = of("result"), of("order"), of("dry_order")
    lines = ["## 오버나잇", ""]
    for x in of("reconcile"):
        lines.append(f"- 기록 정리: {_name(x.get('code'))} {x.get('recorded')}주는 계좌에 없어 기록만 지웠습니다 (손익 모름)")
    lines += _sell_lines([r for r in results if r.get("side") == "SELL"])
    lines += _buy_lines([r for r in results if r.get("side") == "BUY"])
    last = next((r for r in reversed(results) if "cum_pnl" in r), None)
    if last is not None:
        lines.append(f"- 누적 손익 {_won(last.get('cum_pnl'), sign=True)}원 (고점 {_won(last.get('peak_pnl'), sign=True)}원)"
                     f" · 고점 대비 낙폭 {_pct(last.get('drawdown'))} / 한도 {_pct(last.get('dd_limit'), 'g')}")
    for h in of("halt"):
        lines.append(f"- **낙폭 한도 정지**: {h.get('reason')}")
    for x in of("resume"):
        lines.append(f"- 재개 (대시보드): 누적 {_won(x.get('peak_pnl'), sign=True)}원을 새 고점으로 (정지 사유: {x.get('reason')})")
    if dry:
        items = ", ".join(f"{'매도' if o.get('side') == 'SELL' else '매수'} {_name(o.get('code'))} {o.get('qty')}주 @ "
                          + (f"{_won(o['price'])}원" if o.get("price") is not None else "호가 없음") for o in dry)
        lines.append(f"- dry run 주문 (실제 주문 없음): {items}")
    if orders:
        failed = sum(1 for o in orders if not o.get("ok") and not o.get("uncertain"))
        unknown = sum(1 for o in orders if o.get("uncertain"))
        extra = ", ".join(t for t in (f"실패 {failed}" if failed else "", f"결과 불명 {unknown}" if unknown else "") if t)
        lines.append(f"- 주문 {len(orders)}건" + (f" ({extra})" if extra else ""))
    now = now or datetime.now()
    pending = not session_end and day == now.date() and now.time() < FILLS_AT
    lines += _fill_lines(root, day, overnight_codes(root, [day]), bool(orders), pending)
    if len(lines) == 2:
        lines.append("- 읽을 수 있는 기록이 없습니다")
    return "\n".join(lines).rstrip() + "\n"
