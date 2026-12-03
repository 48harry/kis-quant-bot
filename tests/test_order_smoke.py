"""
모의계좌 주문 스모크 스크립트 (scripts/order_smoke.py) - 가짜 kis_auth·가짜 계좌로 흐름만 확인한다 (실제 주문 없음).
"""

import pandas as pd
import pytest

from scripts import order_smoke as smoke
from strategy_builder.core import data_fetcher
from tests.conftest import FakeResp

ORDER = "/uapi/domestic-stock/v1/trading/order-cash"


class Account:
    """가짜 모의 계좌: 주문 응답(접수·거부)과 체결(즉시·안 됨)을 흉내 낸다."""

    def __init__(self, fake_ka, monkeypatch, reject=None, fill=True, holdings_ok=True):
        self.qty, self.orders, self.fills, self.cancels = 3, [], [], []
        self.reject, self.fill, self.holdings_ok = reject, fill, holdings_ok

        def responder(url, tr, params):
            if url != ORDER:
                return FakeResp(ok=False, msg_cd="TEST", msg1="unexpected")
            self.orders.append((tr, dict(params)))
            if self.reject:
                return FakeResp(ok=False, msg_cd=self.reject, msg1="모의투자 장종료")
            no = f"000{len(self.orders)}"
            if self.fill:
                side = "BUY" if tr.endswith(("0012U", "0802U")) else "SELL"
                self.qty += 1 if side == "BUY" else -1
                self.fills.append({"order_no": no, "side": side, "qty": 1, "price": 41000.0})
            return FakeResp(output={"ODNO": no})

        fake_ka._state["responder"] = responder
        monkeypatch.setattr(data_fetcher, "get_current_price", lambda code, env: {"price": 41000})
        monkeypatch.setattr(data_fetcher, "get_holdings_checked", lambda env, fresh=False: (
            pd.DataFrame([{"stock_code": "069500", "quantity": self.qty}]) if self.holdings_ok else None))
        monkeypatch.setattr(data_fetcher, "get_daily_fills", lambda env, day=None: {"fills": list(self.fills),
                                                                                   "summary": {}})
        monkeypatch.setattr(data_fetcher, "get_pending_orders", lambda env: (pd.DataFrame(
            [{"order_no": "0001", "stock_code": "069500", "unfilled_qty": 1, "org_no": "9"}]), True))
        monkeypatch.setattr(data_fetcher, "cancel_order", lambda no, code, qty, org, env: (
            self.cancels.append(no), {"success": True})[1])
        monkeypatch.setattr(smoke, "WAIT_SEC", 0.05)


def test_new_tr_round_trip_passes(fake_ka, monkeypatch, capsys):
    acct = Account(fake_ka, monkeypatch)
    assert smoke.main(["--yes"]) == 0
    assert [tr for tr, _ in acct.orders] == ["VTTC0012U", "VTTC0011U"]
    assert acct.orders[1][1]["SLL_TYPE"] == "01" and acct.orders[0][1]["EXCG_ID_DVSN_CD"] == "KRX"
    out = capsys.readouterr().out
    assert "✔ 체결 조회 (VTTC0081R) - 오늘 체결 2건, 이번 주문 2/2건" in out and "결과: 통과" in out


def test_old_tr_option(fake_ka, monkeypatch):
    acct = Account(fake_ka, monkeypatch)
    assert smoke.main(["--yes", "--tr", "old"]) == 0
    assert [tr for tr, _ in acct.orders] == ["VTTC0802U", "VTTC0801U"] and "SLL_TYPE" not in acct.orders[0][1]


def test_market_closed_rejection_skips_sell(fake_ka, monkeypatch, capsys):
    acct = Account(fake_ka, monkeypatch, reject="40580000")
    assert smoke.main(["--yes"]) == 1
    assert len(acct.orders) == 1  # 매수가 거부되면 매도하지 않는다
    out = capsys.readouterr().out
    assert "✘ 매수 1주 (VTTC0012U) - 거부 [40580000] 모의투자 장종료" in out and "체결 조회" in out


def test_accepted_but_unfilled_buy_is_cancelled(fake_ka, monkeypatch, capsys):
    acct = Account(fake_ka, monkeypatch, fill=False)
    assert smoke.main(["--yes"], ) == 1
    assert acct.cancels == ["0001"] and len(acct.orders) == 1
    assert "미체결 취소 - 0001:취소" in capsys.readouterr().out


def test_holdings_failure_stops_before_ordering(fake_ka, monkeypatch):
    acct = Account(fake_ka, monkeypatch, holdings_ok=False)
    assert smoke.main(["--yes"]) == 1 and acct.orders == []


def test_refuses_without_paper_account(fake_ka, monkeypatch, capsys):
    acct = Account(fake_ka, monkeypatch)
    monkeypatch.setattr(fake_ka, "isPaperTrading", lambda: False, raising=False)
    assert smoke.main(["--yes"]) == 1 and acct.orders == []
    assert "모의 서버가 아님" in capsys.readouterr().out


def test_asks_before_ordering(fake_ka, monkeypatch):
    acct = Account(fake_ka, monkeypatch)
    assert smoke.main([], ask=lambda q: "n") == 1 and acct.orders == []
    assert smoke.main([], ask=lambda q: "y") == 0 and len(acct.orders) == 2


def test_fills_query_failure_and_cancel_failures(fake_ka, monkeypatch, capsys):
    acct = Account(fake_ka, monkeypatch, fill=False)
    monkeypatch.setattr(data_fetcher, "get_daily_fills", lambda env, day=None: None)
    monkeypatch.setattr(data_fetcher, "cancel_order", lambda *a: {"success": False})
    assert smoke.main(["--yes"]) == 1
    out = capsys.readouterr().out
    assert "0001:취소 실패" in out and "✘ 체결 조회 (VTTC0081R) - 조회 실패" in out
    monkeypatch.setattr(data_fetcher, "get_pending_orders", lambda env: (pd.DataFrame(), False))
    assert smoke._cancel_open("069500").startswith("미체결 조회 실패")
    monkeypatch.setattr(data_fetcher, "get_pending_orders", lambda env: (pd.DataFrame(), True))
    assert smoke._cancel_open("069500") == "미체결 없음"
    assert acct.qty == 3


def test_price_failure_and_sell_rejection(fake_ka, monkeypatch, capsys):
    acct = Account(fake_ka, monkeypatch)
    monkeypatch.setattr(data_fetcher, "get_current_price", lambda code, env: {})
    orig = fake_ka._state["responder"]

    def reject_sell(url, tr, params):
        if tr.endswith("0011U"):
            return FakeResp(ok=False, msg_cd="", msg1="")
        return orig(url, tr, params)

    fake_ka._state["responder"] = reject_sell
    assert smoke.main(["--yes"]) == 1
    out = capsys.readouterr().out
    assert "✘ 현재가 - 조회 실패" in out and "✘ 매도 1주 (VTTC0011U) - 주문 안 됨" in out
    assert acct.qty == 4  # 매도 거부 - 남은 1주는 사람이 정리 (결과 표가 알린다)


@pytest.fixture(autouse=True)
def _restore_flag(monkeypatch):
    monkeypatch.setenv("KIS_NEW_TR_IDS", "")  # 스크립트가 바꾸는 환경변수를 테스트 뒤 되돌린다
