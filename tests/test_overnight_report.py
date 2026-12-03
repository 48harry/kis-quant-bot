"""오버나잇 일일 보고서 절 (runtime/overnight_report.py) - overnight-날짜.jsonl·fills-날짜.jsonl → 마크다운, KIS 호출 없음."""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any, Dict, List

from strategy_builder.runtime import fills_report as fr
from strategy_builder.runtime.overnight_report import overnight_section

DAY = date(2026, 10, 22)
CODE = "102110"


def _write(tmp_path, rows: List[Dict[str, Any]], tail: str = "") -> None:
    (tmp_path / f"overnight-{DAY.isoformat()}.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows) + tail, encoding="utf-8")


def _totals(cum: float = 9_663, peak: float = 9_663, dd: float = 0.0) -> Dict[str, Any]:
    return {"cum_pnl": cum, "peak_pnl": peak, "drawdown": dd, "dd_limit": 15.0}


def _sell(status: str = "done", **kw: Any) -> Dict[str, Any]:
    return {"kind": "result", "side": "SELL", "status": status, "day": DAY.isoformat(), "held": {CODE: 10},
            "sold": {CODE: 10}, "proceeds": 959_950.0, "pnl": 9_663.4, "left": {}, "notes": {}, **_totals(), **kw}


def _buy(status: str = "done", **kw: Any) -> Dict[str, Any]:
    return {"kind": "result", "side": "BUY", "status": status, "day": DAY.isoformat(), "budget": 1_000_000,
            "targets": {CODE: 10}, "bought": {CODE: 10}, "cost": 950_050.0, "left": {}, "notes": {}, **_totals(),
            **kw}


def _order(side: str, qty: int, price: int, ok: bool = True) -> Dict[str, Any]:
    return {"kind": "order", "code": CODE, "side": side, "qty": qty, "price": price, "ok": ok, "uncertain": False,
            "order_no": "1", "error": "" if ok else "거부"}


def test_section_none_without_file(tmp_path):
    assert overnight_section(tmp_path, DAY) is None


def test_section_lists_sell_buy_and_cumulative(tmp_path):
    _write(tmp_path, [{"kind": "sell_plan", "held": {CODE: 10}}, _order("SELL", 10, 95_995), _sell(),
                      {"kind": "buy_plan", "budget": 1_000_000, "cash": 990_000, "asks": {CODE: 95_005},
                       "held": {CODE: 0}, "targets": {CODE: 10}, "notes": {}},
                      _order("BUY", 10, 95_005), _buy()])
    text = overnight_section(tmp_path, DAY)
    assert text.startswith("## 오버나잇\n")
    assert "- 아침 매도 [done]: TIGER 200 10주 · 959,950원 · 지난밤 +9,663원" in text
    assert "- 매수 [done]: 예산 1,000,000원 · 목표 TIGER 200 10주 · 산 TIGER 200 10주 · 950,050원" in text
    assert "- 누적 손익 +9,663원 (고점 +9,663원) · 고점 대비 낙폭 0.0% / 한도 15%" in text
    assert "- 주문 2건" in text


def test_section_partial_left_and_notes(tmp_path):
    _write(tmp_path, [_sell("partial", sold={CODE: 6}, proceeds=575_970.0, pnl=-1_234.0, left={CODE: 4}),
                      _buy("partial", bought={CODE: 7}, cost=665_035.0, left={CODE: 3},
                           notes={CODE: "스프레드 0.62%"}, **_totals(cum=-1_234, peak=0, dd=0.12)),
                      _order("BUY", 1, 95_005, ok=False), {**_order("BUY", 1, 95_005, ok=False), "uncertain": True}])
    text = overnight_section(tmp_path, DAY)
    assert "- 아침 매도 [partial]: TIGER 200 6주 · 575,970원 · 지난밤 -1,234원 · 못 판 TIGER 200 4주" in text
    assert "· 산 TIGER 200 7주 · 665,035원 · 못 산 TIGER 200 3주" in text
    assert "  - TIGER 200: 스프레드 0.62%" in text
    assert "- 누적 손익 -1,234원 (고점 +0원) · 고점 대비 낙폭 0.1% / 한도 15%" in text
    assert "- 주문 2건 (실패 1, 결과 불명 1)" in text


def test_section_shows_halt_and_dry_run(tmp_path):
    _write(tmp_path, [{"kind": "sell_plan", "held": {CODE: 10}},
                      {"kind": "dry_order", "code": CODE, "side": "SELL", "qty": 10, "price": 94_995},
                      _sell("dry_run", sold={}, proceeds=0.0, pnl=0.0, left={CODE: 10}),
                      {"kind": "halt", "reason": "누적 -160,000원, 고점 대비 16.0% ≥ 15%", "cum_pnl": -160_000,
                       "peak_pnl": 0, "drawdown": 16.0},
                      {"kind": "dry_order", "code": CODE, "side": "BUY", "qty": 10, "price": None},
                      _buy("dry_run", bought={}, cost=0.0)])
    text = overnight_section(tmp_path, DAY)
    assert "- 아침 매도 [dry_run]: 계획 TIGER 200 10주 (주문 없음)" in text
    assert "- 매수 [dry_run]: 예산 1,000,000원 · 목표 TIGER 200 10주 (주문 없음)" in text
    assert "- dry run 주문 (실제 주문 없음): 매도 TIGER 200 10주 @ 94,995원, 매수 TIGER 200 10주 @ 호가 없음" in text
    assert "- **낙폭 한도 정지**: 누적 -160,000원, 고점 대비 16.0% ≥ 15%" in text
    assert "주문 0건" not in text and "실제 체결" not in text  # 실제 주문이 없으면 체결 대조도 없다


def test_section_sell_none_shown_once_and_reconcile(tmp_path):
    _write(tmp_path, [{"kind": "reconcile", "code": CODE, "recorded": 10},
                      _sell("none", held={}, sold={}, proceeds=0.0, pnl=0.0),
                      _sell("none", held={}, sold={}, proceeds=0.0, pnl=0.0),  # 세션을 다시 시작한 날
                      _buy("none", budget=50_000, targets={CODE: 0}, bought={}, cost=0.0)])
    text = overnight_section(tmp_path, DAY)
    assert text.count("- 아침 매도: 팔 것 없음") == 1
    assert "- 매수 [none]: 예산 50,000원 · 목표 없음 (살 수 있는 주식 없음)" in text
    assert "- 기록 정리: TIGER 200 10주는 계좌에 없어 기록만 지웠습니다 (손익 모름)" in text
    _write(tmp_path, [_sell("none", held={}, sold={}, proceeds=0.0, pnl=0.0), _sell()])
    assert "팔 것 없음" not in overnight_section(tmp_path, DAY)  # 판 시도가 있으면 '없음' 줄은 뺀다


def test_section_shows_actual_fills_for_overnight_codes(tmp_path):
    _write(tmp_path, [_order("SELL", 10, 95_995), _sell(), _order("BUY", 10, 95_005), _buy()])
    fills = [{"date": DAY.isoformat(), "time": t, "order_no": t, "side": side, "code": code, "name": name,
              "qty": qty, "price": float(price), "amount": qty * price}
             for t, side, code, name, qty, price in [
                 ("09:00:30", "SELL", CODE, "TIGER 200", 10, 95_995),
                 ("10:00:00", "BUY", "229200", "KODEX 코스닥150", 5, 12_000),
                 ("15:12:10", "BUY", CODE, "TIGER 200", 6, 95_005),
                 ("15:12:40", "BUY", CODE, "TIGER 200", 4, 95_010)]]
    fr.write_fills(tmp_path, DAY, fills, {"fees_est": 100, "ccld_amt": 0})
    text = overnight_section(tmp_path, DAY)
    assert "| TIGER 200 102110 | 10주 | 950,070원 | 10주 | 959,950원 |" in text
    assert "229200" not in text and "코스닥" not in text


def test_section_fills_missing_or_empty(tmp_path):
    _write(tmp_path, [_order("BUY", 10, 95_005), _buy()])
    assert "- 실제 체결: 체결 내역 파일이 없습니다" in overnight_section(tmp_path, DAY)
    fr.write_fills(tmp_path, DAY, [], {"fees_est": 0, "ccld_amt": 0})
    assert "- 실제 체결: 오버나잇 종목 체결이 없습니다" in overnight_section(tmp_path, DAY)


def test_section_fills_missing_before_close_is_not_a_failure(tmp_path):
    # 2026-11-20 코드 리뷰: 장 마감 전에 만든 하루 보고서(대시보드·15:30 전 점검)가 체결 내역 파일이 아직 없는 것을
    # '봇이 돌지 않았거나 조회 실패' 로 적었다 - 체결 내역은 세션 종료(main.close_of_day) 때 받는다
    _write(tmp_path, [_order("SELL", 10, 95_995), _sell()])
    missing = "- 실제 체결: 체결 내역 파일이 없습니다 (세션 종료 때 봇이 돌지 않았거나 조회 실패)"
    before = overnight_section(tmp_path, DAY, now=datetime(2026, 10, 22, 11, 0))
    assert "- 실제 체결: 아직 체결 내역이 없습니다 (장 마감 전 보고서 - 세션 종료 때 받습니다)" in before
    for now in (datetime(2026, 10, 22, 15, 30), datetime(2026, 10, 23, 9, 0)):  # 장 마감 뒤·다음 날은 실패 문구
        assert missing in overnight_section(tmp_path, DAY, now=now)
    # 세션 종료 보고서는 체결 조회를 한 뒤다 - 킬 스위치로 15:30 전에 끝나 조회가 실패했어도 '아직' 이 아니다 (2026-11-20 검증)
    assert missing in overnight_section(tmp_path, DAY, now=datetime(2026, 10, 22, 11, 0), session_end=True)


def test_section_shows_dashboard_resume(tmp_path):
    _write(tmp_path, [{"kind": "resume", "peak_pnl": -50_000, "reason": "누적 -50,000원, 고점 대비 5.0% ≥ 5%"}])
    text = overnight_section(tmp_path, DAY)
    assert "- 재개 (대시보드): 누적 -50,000원을 새 고점으로 (정지 사유: 누적 -50,000원, 고점 대비 5.0% ≥ 5%)" in text


def test_section_tolerates_broken_rows(tmp_path):
    _write(tmp_path, [_sell(sold="x", pnl="?", proceeds=None), _buy(targets=None, budget="?", cost="?", drawdown="?"),
                      {"kind": "result", "side": "BUY"}, {"kind": "halt"}, {"kind": "dry_order"},
                      {"kind": "reconcile"}], tail="{잘린 줄\n[1, 2]\n")
    text = overnight_section(tmp_path, DAY)
    assert text.startswith("## 오버나잇") and "지난밤 ?원" in text and "낙폭 ? /" in text
    _write(tmp_path, [], tail="{잘린 줄\n")
    assert overnight_section(tmp_path, DAY) == "## 오버나잇\n\n- 읽을 수 있는 기록이 없습니다\n"
