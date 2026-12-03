"""
새 주문·체결 조회 TR_ID (2026-10-18 점검 5단계)

KIS 는 현금 주문 TR_ID 를 TTTC0802U/0801U → TTTC0012U/0011U(거래소 구분 EXCG_ID_DVSN_CD·매도유형 SLL_TYPE·조건가격
CNDT_PRIC 추가), 주식일별주문체결조회를 TTTC8001R → TTTC0081R 로 바꿨다. 예전 것은 모의·실전에서 동작이 확인됐고 새 것은
아직이므로 .env KIS_NEW_TR_IDS(demo / real / all, 쉼표 목록)로 계좌별로 켠다 - 기본은 모두 예전 TR_ID.
"""

import asyncio

import pytest

from strategy_builder.core import data_fetcher, kis_tr
from strategy_builder.core.order_executor import OrderExecutor
from strategy_builder.core.signal import Action, Signal
from tests.conftest import FakeResp
from tests.test_integration_session import LONG, _run_session, session  # noqa: F401 (fixture)


@pytest.mark.parametrize("raw, demo, real", [
    ("", False, False), ("demo", True, False), ("real", False, True), ("all", True, True),
    ("Demo, REAL", True, True), ("  ", False, False), ("# 주석", False, False),
])
def test_flag_per_account(monkeypatch, raw, demo, real):
    monkeypatch.setenv("KIS_NEW_TR_IDS", raw)
    assert kis_tr.use_new_tr_ids(False) is demo and kis_tr.use_new_tr_ids(True) is real


def test_unknown_flag_value_warns_once_and_stays_old(monkeypatch, caplog):
    kis_tr._WARNED.clear()
    monkeypatch.setenv("KIS_NEW_TR_IDS", "yes")
    with caplog.at_level("WARNING"):
        assert kis_tr.use_new_tr_ids(False) is False and kis_tr.use_new_tr_ids(True) is False
    assert caplog.text.count("KIS_NEW_TR_IDS") == 1


def test_tr_ids_and_extra_fields(monkeypatch):
    monkeypatch.delenv("KIS_NEW_TR_IDS", raising=False)
    assert (kis_tr.order_tr(True, True), kis_tr.order_tr(False, True)) == ("TTTC0802U", "TTTC0801U")
    assert kis_tr.order_extra(True, True) == {} and kis_tr.daily_ccld_tr(True) == "TTTC8001R"
    assert kis_tr.daily_ccld_extra(True) == {}
    monkeypatch.setenv("KIS_NEW_TR_IDS", "all")
    assert (kis_tr.order_tr(True, True), kis_tr.order_tr(False, False)) == ("TTTC0012U", "TTTC0011U")
    assert kis_tr.order_extra(True, True) == {"EXCG_ID_DVSN_CD": "KRX", "SLL_TYPE": "", "CNDT_PRIC": ""}
    assert kis_tr.order_extra(False, True) == {"EXCG_ID_DVSN_CD": "KRX", "SLL_TYPE": "01", "CNDT_PRIC": ""}  # 일반매도
    assert kis_tr.daily_ccld_tr(False) == "TTTC0081R" and kis_tr.daily_ccld_extra(False) == {"EXCG_ID_DVSN_CD": "ALL"}


def _order(fake_ka, env_dv, action):
    fake_ka._state["responder"] = lambda url, tr, params: FakeResp(output={"ODNO": "1"})
    ex = OrderExecutor(env_dv=env_dv)
    sig = Signal(stock_code="069500", stock_name="KODEX 200", action=action, strength=0.9, reason="smoke", quantity=1)
    assert not ex._execute_order(sig, "01", "0", 1).empty
    return fake_ka._state["calls"][-1]


def test_executor_uses_selected_order_tr(fake_ka, monkeypatch):
    monkeypatch.delenv("KIS_NEW_TR_IDS", raising=False)
    call = _order(fake_ka, "demo", Action.BUY)
    assert call["tr_id"] == "VTTC0802U" and "EXCG_ID_DVSN_CD" not in call["params"]
    monkeypatch.setenv("KIS_NEW_TR_IDS", "demo")
    call = _order(fake_ka, "demo", Action.SELL)
    assert call["tr_id"] == "VTTC0011U" and call["params"]["SLL_TYPE"] == "01" and call["params"]["EXCG_ID_DVSN_CD"] == "KRX"
    call = _order(fake_ka, "real", Action.BUY)  # 실전은 켜지 않았다
    assert call["tr_id"] == "TTTC0802U"


def test_daily_ccld_uses_selected_tr(fake_ka, monkeypatch):
    fake_ka._state["responder"] = lambda url, tr, params: FakeResp(output1=[], output2={})
    monkeypatch.setenv("KIS_NEW_TR_IDS", "demo")
    data_fetcher.get_pending_orders("demo")
    call = fake_ka._state["calls"][-1]
    assert call["tr_id"] == "VTTC0081R" and call["params"]["EXCG_ID_DVSN_CD"] == "ALL"
    data_fetcher.get_daily_fills("real")
    assert fake_ka._state["calls"][-1]["tr_id"] == "TTTC8001R"
    assert "EXCG_ID_DVSN_CD" not in fake_ka._state["calls"][-1]["params"]


def test_session_logs_which_tr_ids_are_used(session, monkeypatch):  # noqa: F811
    monkeypatch.setenv("KIS_NEW_TR_IDS", "demo")
    session({"069500": LONG})
    assert asyncio.run(_run_session()) == "market_closed"
    assert any(m.startswith("주문·체결 조회 TR_ID: 새 TTTC0012U/TTTC0011U, TTTC0081R") for m in session.log)


def test_daily_ccld_tr_can_be_forced(monkeypatch, fake_ka):
    monkeypatch.delenv("KIS_NEW_TR_IDS", raising=False)
    assert kis_tr.daily_ccld_tr(True, new=True) == "TTTC0081R" and kis_tr.daily_ccld_extra(True, new=True)
    monkeypatch.setenv("KIS_NEW_TR_IDS", "all")
    assert kis_tr.daily_ccld_tr(False, new=False) == "TTTC8001R" and kis_tr.daily_ccld_extra(False, new=False) == {}
    fake_ka._state["responder"] = lambda url, tr, params: FakeResp(output1=[], output2={})
    monkeypatch.delenv("KIS_NEW_TR_IDS", raising=False)
    data_fetcher.get_daily_fills("demo", new_tr=True)  # 지난 날짜 채우기: 예전 TR 은 모의에서 행을 주지 않는다
    assert fake_ka._state["calls"][-1]["tr_id"] == "VTTC0081R"
