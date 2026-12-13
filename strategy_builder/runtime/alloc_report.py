"""
자산배분(alloc) 일일 보고서 절 - logs/<env>/alloc-날짜.jsonl 의 계획·뉴스 스탠스·주문·결과·낙폭 고점 조정·정지를 마크다운으로.

하루 보고서를 쓸 때 `log_analysis.day_sections` 가 끝에 붙인다(세션 종료·`analyze_logs.py`·대시보드 모두 `write_report`).
깨진 기록(강제 종료로 잘린 줄·숫자나 dict 가 아닌 값)은 건너뛰거나 글자 그대로 보인다 - 기록 한 줄 때문에 절을 잃지 않게.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any, Dict, Optional

from strategy_builder.strategies.news import SATELLITE_NAMES

from .log_analysis import iter_jsonl


def _is_num(v: Any) -> bool:
    """bool 이 아닌 숫자인지."""
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _won(v: Any) -> str:
    """원 금액 표기 (천 단위 쉼표, 소수 없음) - 숫자가 아니면(깨진 기록) 그대로 글자로."""
    return f"{v:,.0f}" if _is_num(v) else str(v)


def _share(v: Any) -> str:
    """비중 % 표기 (소수 없음) - 숫자가 아니면 그대로 글자로."""
    return f"{v:.0%}" if _is_num(v) else str(v)


def _price(v: Any) -> str:
    """가격 표기 (천 단위 쉼표, 정수면 소수 없이 - 호가 중간가는 x.5 가 있다), 숫자가 아니면 그대로, 없으면 '-'."""
    if v is None:
        return "-"
    if not _is_num(v):
        return str(v)
    return f"{v:,.0f}" if float(v).is_integer() else f"{v:,.1f}"


def _levels(names: Dict[str, str], close: Dict[str, Any], sma: Dict[str, Any]) -> str:
    """'종목 종가 / 120일선 (차이%)' 목록 - 120일선은 원 단위로 반올림, 둘 다 숫자일 때만 차이를 붙인다."""
    out = []
    for c, px in close.items():
        ma = sma.get(c)
        gap = f" ({px / ma - 1:+.1%})" if _is_num(px) and _is_num(ma) and ma else ""
        out.append(f"{names.get(c, c)} {_price(px)} / {'-' if ma is None else _won(ma)}{gap}")
    return ", ".join(out)


def _obj(v: Any) -> Dict[str, Any]:
    """dict 면 그대로, 아니면(없음·깨진 기록) 빈 dict."""
    return v if isinstance(v, dict) else {}


def _why(status: Any, target: Any, held: Any, price: Any, weight: Any, budget: Any, band: Any) -> str:
    """주문이 없던 이유 한마디 (표의 '비고' 칸) - 비중·목표·보유만으로는 왜 안 샀는지 안 보였다 (12/1).

    Args:
        status: 결과 상태 - "none"(재조정 폭 안)일 때만 폭 안을 말한다.
        target: 목표 주식 수.
        held: 재조정 전 보유 주식 수.
        price: 목표를 낸 1주 가격 (호가 중간가).
        weight: 목표 비중 (뉴스 스탠스 반영 뒤, 0~1).
        budget: 예산(원) - 비중의 분모.
        band: 재조정 폭(%p) - 계획 기록에 없으면 None.

    Returns:
        '폭 N%p 안 (차이 X%p)'(목표 ≠ 보유인데 재조정 없음) · '1주 미만 (목표 금액 < 1주 값)'(비중은 있는데 0주) · ''.
    """
    if not (_is_num(price) and price > 0 and _is_num(budget) and budget > 0 and _is_num(target) and _is_num(held)):
        return ""
    if status == "none" and target != held:
        gap = abs(target - held) * price / budget * 100
        return f"폭 {band:g}%p 안 (차이 {gap:.1f}%p)" if _is_num(band) else f"폭 안 (차이 {gap:.1f}%p)"
    if target == 0 and held == 0 and _is_num(weight) and 0 < weight * budget < price:
        return f"1주 미만 ({_won(weight * budget)}원 < {_price(price)}원)"
    return ""


def alloc_section(log_dir: Path, day: date) -> Optional[str]:
    """그날 자산배분 기록을 보고서 절로 만든다.

    Args:
        log_dir: 로그 폴더 (logs/<env>).
        day: 날짜.

    Returns:
        "## 자산배분" 으로 시작하는 마크다운, 기록 파일이 없으면 None.
    """
    path = Path(log_dir) / f"alloc-{day.isoformat()}.jsonl"
    if not path.exists():
        return None
    rows = list(iter_jsonl([path]))  # 잘린 줄(한글 가운데서 잘려도)·객체가 아닌 줄은 건너뜀
    plans = [r for r in rows if r.get("kind") == "plan"]
    results = [r for r in rows if r.get("kind") == "result"]
    orders = [r for r in rows if r.get("kind") == "order"]
    halts = [r for r in rows if r.get("kind") == "halt"]
    stances = [r for r in rows if r.get("kind") == "stance"]
    rebases = [r for r in rows if r.get("kind") == "peak_rebase"]
    names: Dict[str, str] = dict(SATELLITE_NAMES)  # 뉴스 위성은 계획에 이름이 없다
    lines = ["## 자산배분", ""]
    if plans:
        p = plans[-1]
        names.update(_obj(p.get("names")))
        signal = _obj(p.get("params")).get("signal", "")
        weights = ", ".join(f"{names.get(c, c)} {_share(w)}" for c, w in _obj(p.get("weights")).items())
        if (p.get("signal") or signal) == "rotation":
            scores = _obj(p.get("scores"))
            ranks = _obj(p.get("rank"))
            order = sorted(ranks, key=lambda c: ranks[c] if _is_num(ranks[c]) else 1e9)
            ranking = ", ".join(f"{names.get(c, c)} {scores[c]:.1%}" if _is_num(scores.get(c)) else f"{names.get(c, c)} -"
                                for c in order)
            lines.append(f"- 계획 (rotation, {p.get('last_bar')} 종가 · 결정 {p.get('decided_on')}): {weights} · 순위 {ranking}")
        else:
            lines.append(f"- 계획 ({signal}, {p.get('last_bar')} 종가): {weights}")
        close = _obj(p.get("close"))
        if close:  # 2026-11-25~ 기록 (예전 계획은 이 줄 없음)
            lines.append(f"- 종가 vs 120일선 ({p.get('last_bar')} 종가): {_levels(names, close, _obj(p.get('sma120')))}")
    else:
        lines.append("- 계획 없음 (일봉 조회·검사 실패 - 이벤트 확인)")
    if stances:
        s = stances[-1]
        ev = s.get("events")
        events = (", ".join(str(e) for e in ev) if isinstance(ev, list) else str(ev or "")) or "없음"
        what = s.get("tilt") or s.get("reason") or "적용 안 함 - 기본 비중"
        lines.append(f"- 뉴스 스탠스 [{s.get('status')}]: {what} (사건: {events})")
    if orders:
        failed = sum(1 for o in orders if not o.get("ok"))
        lines.append(f"- 주문 {len(orders)}건" + (f" (실패 {failed})" if failed else ""))
    if results:
        r = results[-1]
        lines.append(f"- 재조정 [{r.get('status')}]: 예산 {_won(r.get('budget', 0))}원, 자산 {_won(r.get('equity', 0))}원")
        target, held, after = _obj(r.get("target")), _obj(r.get("held")), _obj(r.get("after"))
        prices = r.get("prices")  # 2026-11-25~ 기록: 목표 주식 수를 낸 호가 중간가 (예전 결과는 칸 없음)
        if target:
            head, rule = ("| 종목 | 목표 주 | 전 | 후 | 재조정 중간가 | 비고 |", "|---|---:|---:|---:|---:|---|") \
                if prices is not None else ("| 종목 | 목표 주 | 전 | 후 |", "|---|---:|---:|---:|")
            lines += ["", head, rule]
            target_weights = _obj(r.get("weights"))
            band = _obj(plans[-1].get("params")).get("band") if plans else None
            for c, n in target.items():
                h = held.get(c, 0)
                row = f"| {names.get(c, c)} | {n} | {h} | {after.get(c, '-') if after else '-'} |"
                if prices is not None:
                    px = _obj(prices).get(c)
                    why = _why(r.get("status"), n, h, px, target_weights.get(c), r.get("budget"), band)
                    row += f" {_price(px)} | {why} |"
                lines.append(row)
            lines.append("")
        for c, why in _obj(r.get("notes")).items():
            lines.append(f"- {names.get(c, c)}: {why}")
        for key, verb in (("sell", "매도"), ("buy", "매수")):  # 주문 라운드 기록: 막힌 사유·목표보다 더 체결(2026-12-02~)
            side = _obj(r.get(key))
            for c, why in _obj(side.get("notes")).items():
                lines.append(f"- {names.get(c, c)} ({verb}): {why}")
            over = _obj(side.get("over"))
            if over:
                lines.append(f"- **목표보다 더 체결** ({verb}): "
                             + ", ".join(f"{names.get(c, c)} {n}주" for c, n in over.items()) + " - 계좌 확인")
    for x in rebases:  # 실행기 이벤트와 같은 표기 (고점을 비웠으면 '없음')
        old, new = _won(x.get("old_peak")), x.get("new_peak")
        to = f"{old} → {_won(new)}원" if new is not None else f"{old}원 → 없음 (다음 측정값이 고점)"
        lines.append(f"- 낙폭 고점 조정 (뉴스 스탠스 설정 {'켬' if x.get('enabled') else '끔'}): {to}")
    for h in halts:
        lines.append(f"- **낙폭 한도 정지**: {h.get('reason')}")
    return "\n".join(lines).rstrip() + "\n"
