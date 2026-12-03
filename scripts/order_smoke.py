"""
모의계좌 주문 스모크 - 1주 매수 → 1주 매도 → 그날 체결 조회로 주문·체결 조회 TR_ID 를 실제 서버에서 확인한다 (모의 전용)

    python scripts/order_smoke.py                  # 새 TR_ID (VTTC0012U/0011U, 체결 조회 VTTC0081R)
    python scripts/order_smoke.py --tr old         # 예전 TR_ID (VTTC0802U/0801U, VTTC8001R)
    python scripts/order_smoke.py --code 229200 --yes

- 실전 계좌는 쓰지 않는다: KIS_ENV 와 관계없이 모의(vps)로 인증하고, 인증 뒤 모의가 아니면 멈춘다.
- 시장가 1주 (모의 예수금). 장 시간이 아니면 KIS 가 주문을 거부한다 - 그래도 인증·요청 형식·체결 조회 TR_ID 는
  확인된다(결과 표에 거부 코드가 나온다). 매수가 접수됐는데 체결되지 않으면 그 종목 미체결 주문을 취소한다.
- 체결 확인은 주문 전후 잔고(최대 WAIT_SEC), 마지막에 그날 체결 내역에서 두 주문번호를 찾는다.
- 인증 때 토큰을 새로 받으면 KIS 알림톡이 간다 (그날 받은 토큰이 있으면 다시 쓴다).
- 모든 단계가 통과하면 종료 코드 0. 결과를 보고 .env 에 KIS_NEW_TR_IDS=demo 를 넣어 모의 봇을 새 TR_ID 로 돌린다.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from pathlib import Path
from typing import Callable, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import kis_auth as ka  # noqa: E402
from strategy_builder.core import data_fetcher, kis_tr  # noqa: E402
from strategy_builder.core.order_executor import OrderExecutor  # noqa: E402
from strategy_builder.core.signal import Action, Signal  # noqa: E402

WAIT_SEC = 20.0  # 체결이 잔고에 보일 때까지 기다리는 최대 초
POLL_SEC = 1.0

Step = Tuple[str, bool, str]  # (단계, 통과, 설명)


def _qty(code: str) -> Optional[int]:
    """모의 계좌 그 종목 보유 수량 (새로 조회, 실패 None)."""
    df = data_fetcher.get_holdings_checked("demo", fresh=True)
    if df is None:
        return None
    rows = df[df["stock_code"] == code] if not df.empty else df
    return int(rows["quantity"].sum()) if not rows.empty else 0


def _wait_qty(code: str, target: int, sleep: Callable[[float], None]) -> Optional[int]:
    """보유 수량이 target 이 될 때까지 최대 WAIT_SEC 기다린다.

    Returns:
        마지막으로 본 수량 (조회 실패면 None).
    """
    seen: Optional[int] = None
    end = time.monotonic() + WAIT_SEC
    while True:
        seen = _qty(code)
        if seen == target or time.monotonic() >= end:
            return seen
        sleep(POLL_SEC)


def _order(ex: OrderExecutor, code: str, name: str, action: Action) -> Tuple[bool, str, str]:
    """시장가 1주 주문. Returns: (접수됨, 주문번호, 설명)."""
    sig = Signal(stock_code=code, stock_name=name, action=action, strength=0.9, reason="주문 스모크", quantity=1)
    res = ex.execute_signal(sig, verify_holding=False)
    if res.empty:
        code_, msg = res.attrs.get("error_code", ""), res.attrs.get("error_msg", "")
        return False, "", f"거부 [{code_}] {msg}".strip() if code_ or msg else "주문 안 됨"
    order_no = str(res.iloc[0].get("ODNO") or res.iloc[0].get("odno") or "")
    return True, order_no, f"접수 주문번호 {order_no}"


def _cancel_open(code: str) -> str:
    """그 종목 미체결 주문을 모두 취소한다 (매수가 접수됐는데 체결이 안 된 경우)."""
    df, ok = data_fetcher.get_pending_orders("demo")
    if not ok:
        return "미체결 조회 실패 - HTS 에서 확인하세요"
    rows = df[df["stock_code"] == code] if not df.empty else df
    done = []
    for _, r in rows.iterrows():
        res = data_fetcher.cancel_order(str(r["order_no"]), code, int(r["unfilled_qty"]), str(r.get("org_no") or ""), "demo")
        done.append(f"{r['order_no']}:{'취소' if res.get('success') else '취소 실패'}")
    return ", ".join(done) or "미체결 없음"


def run(code: str, use_new: bool, sleep: Callable[[float], None] = time.sleep) -> List[Step]:
    """스모크 단계를 차례로 실행한다 (앞 단계가 안 되면 뒤 주문은 건너뛴다).

    Args:
        code: 종목코드.
        use_new: 새 TR_ID 를 쓸지.
        sleep: 대기 함수 (테스트가 바꾼다).

    Returns:
        단계 결과 목록.
    """
    steps: List[Step] = []
    os.environ["KIS_NEW_TR_IDS"] = "demo" if use_new else ""
    tr = f"{data_fetcher.tr_id_for(kis_tr.order_tr(True, False), 'demo')}/" \
         f"{data_fetcher.tr_id_for(kis_tr.order_tr(False, False), 'demo')}"
    ccld_tr = data_fetcher.tr_id_for(kis_tr.daily_ccld_tr(False), "demo")
    authed = ka.auth(svr="vps")
    if not authed or not ka.isPaperTrading():
        steps.append(("인증 (모의)", False, "모의 인증 실패 또는 모의 서버가 아님 - 주문하지 않습니다"))
        return steps
    steps.append(("인증 (모의)", True, "vps"))
    quote = data_fetcher.get_current_price(code, "demo")
    name = str(quote.get("name") or code) if quote else code
    steps.append(("현재가", bool(quote), f"{quote.get('price', 0):,}원" if quote else "조회 실패"))
    before = _qty(code)
    if before is None:
        steps.append(("주문 전 잔고", False, "조회 실패 - 주문하지 않습니다"))
        return steps
    steps.append(("주문 전 잔고", True, f"{before}주"))
    ex = OrderExecutor(env_dv="demo")
    ok, buy_no, detail = _order(ex, code, name, Action.BUY)
    steps.append((f"매수 1주 ({tr.split('/')[0]})", ok, detail))
    order_nos = [buy_no] if ok else []
    if ok:
        after = _wait_qty(code, before + 1, sleep)
        filled = after == before + 1
        steps.append(("매수 체결 (잔고)", filled, f"{before} → {after}주"))
        if not filled:
            steps.append(("미체결 취소", True, _cancel_open(code)))
        else:
            ok, sell_no, detail = _order(ex, code, name, Action.SELL)
            steps.append((f"매도 1주 ({tr.split('/')[1]})", ok, detail))
            if ok:
                order_nos.append(sell_no)
                after = _wait_qty(code, before, sleep)
                steps.append(("매도 체결 (잔고)", after == before, f"→ {after}주"))
    fills = data_fetcher.get_daily_fills("demo")
    if fills is None:
        steps.append((f"체결 조회 ({ccld_tr})", False, "조회 실패"))
    else:
        mine = [f for f in fills["fills"] if f["order_no"].lstrip("0") in {n.lstrip("0") for n in order_nos}]
        found = len(mine) == len(order_nos)
        detail = f"오늘 체결 {len(fills['fills'])}건, 이번 주문 {len(mine)}/{len(order_nos)}건" + \
            "".join(f" · {f['side']} {f['qty']}주 @ {f['price']:,.0f}" for f in mine)
        steps.append((f"체결 조회 ({ccld_tr})", found, detail))
    return steps


def main(argv: Optional[List[str]] = None, ask: Callable[[str], str] = input) -> int:
    """스모크 실행 (확인 질문 → 단계 실행 → 결과 표).

    Args:
        argv: 명령줄 인자 (None 이면 sys.argv).
        ask: 확인 질문 함수 (테스트가 바꾼다).

    Returns:
        종료 코드 (모든 단계 통과 0, 아니면 1).
    """
    ap = argparse.ArgumentParser(description="모의계좌 1주 매수·매도로 주문·체결 조회 TR_ID 확인 (모의 전용)")
    ap.add_argument("--code", default="069500", help="종목코드 (기본 KODEX 200)")
    ap.add_argument("--tr", choices=("new", "old"), default="new", help="new: TTTC0012U/0011U·0081R, old: 0802U/0801U·8001R")
    ap.add_argument("--yes", action="store_true", help="확인 질문 없이 실행")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    if not args.yes and ask(f"모의계좌에 {args.code} 1주 시장가 매수·매도 주문을 냅니다. 계속할까요? (y/N) ").strip().lower() != "y":
        print("취소했습니다.")
        return 1
    steps = run(args.code, args.tr == "new")
    for name, ok, detail in steps:
        print(f"{'✔' if ok else '✘'} {name} - {detail}")
    passed = bool(steps) and all(ok for _, ok, _ in steps)
    print("결과:", "통과" if passed else "실패 (장 시간이 아니면 주문은 거부됩니다)")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
