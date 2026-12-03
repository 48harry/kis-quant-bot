"""
실제 체결 대조 (2026-10-18 점검 4단계)

봇의 손익은 '체결 확인 시점 시세'로 낸 추정치다(시장가 체결가·부분 체결·수동 매매를 모른다). 장이 끝나면 KIS
주식일별주문체결조회로 그날 실제 체결을 받아 logs/<env>/fills-날짜.jsonl 에 남기고, 보고서에서 종목별로
실제(FIFO 매칭, KIS 추정 수수료·세금을 거래대금 비율로 차감)와 봇 추정을 나란히 놓는다.

- 체결 조회는 연속조회(tr_cont M/F → N, CTX_AREA_*)를 따라간다 (모의 15건·실전 100건 한 쪽). 미체결 조회도 같은 경로.
- 조회 실패는 None (일부 쪽만 받은 결과를 '전부'로 쓰지 않는다).
- 세션 종료(장 마감·킬 스위치) 때 기록 → 보고서 → 마감 요약 이벤트(알림). 기록 실패가 보고서를 막지 않는다.
"""

import asyncio
import json
from datetime import date

import pytest

import main
from strategy_builder.core import data_fetcher
from strategy_builder.runtime import BOT_STATE
from strategy_builder.runtime import fills_report as fr
from strategy_builder.runtime import log_analysis as la
from tests.conftest import FakeResp
from tests.test_integration_session import LONG, _events, _run_session, session  # noqa: F401 (fixture)

D1, D2 = date(2026, 10, 15), date(2026, 10, 16)
URL = "/uapi/domestic-stock/v1/trading/inquire-daily-ccld"


def _row(odno, side, code, qty, avg, tmd="100001", ord_qty=None, name="KODEX 200"):
    """KIS 주식일별주문체결조회 output1 한 줄 (문자열 숫자)."""
    return {"ord_dt": "20261016", "ord_gno_brno": "01790", "odno": odno, "orgn_odno": "",
            "sll_buy_dvsn_cd": "02" if side == "BUY" else "01", "sll_buy_dvsn_cd_name": "현금매수" if side == "BUY" else "현금매도",
            "pdno": code, "prdt_name": name, "ord_qty": str(ord_qty if ord_qty is not None else qty), "ord_unpr": "0",
            "ord_tmd": tmd, "tot_ccld_qty": str(qty), "avg_prvs": str(avg), "tot_ccld_amt": str(int(qty * avg)),
            "rmn_qty": "0", "ord_dvsn_name": "시장가", "cncl_yn": "N", "inqr_ip_addr": "10.1.2.3"}


# =============================================================================
# KIS 조회 (연속조회)
# =============================================================================

def test_daily_fills_follow_continuation_pages(fake_ka):
    pages = [
        FakeResp(output1=[_row("1", "BUY", "069500", 3, 41000.0, "090101"), _row("2", "BUY", "069500", 0, 0, "090102", 3)],
                 output2={"tot_ccld_amt": "123000", "prsm_tlex_smtl": "18"},
                 ctx_area_fk100="FK1", ctx_area_nk100="NK1", header={"tr_cont": "M"}),
        FakeResp(output1=[_row("3", "SELL", "069500", 3, 41100.0, "093000")],
                 output2={"tot_ccld_amt": "246300", "prsm_tlex_smtl": "35"},
                 ctx_area_fk100="", ctx_area_nk100="", header={"tr_cont": "D"}),
    ]
    fake_ka._state["responder"] = lambda url, tr, params: pages.pop(0)
    got = data_fetcher.get_daily_fills("demo", D2)
    calls = [c for c in fake_ka._state["calls"] if c["url"] == URL]
    assert [c["tr_cont"] for c in calls] == ["", "N"]
    assert calls[0]["tr_id"] == "VTTC8001R" and calls[0]["params"]["CCLD_DVSN"] == "01"
    assert calls[0]["params"]["INQR_STRT_DT"] == calls[0]["params"]["INQR_END_DT"] == "20261016"
    assert (calls[1]["params"]["CTX_AREA_FK100"], calls[1]["params"]["CTX_AREA_NK100"]) == ("FK1", "NK1")
    assert [(f["order_no"], f["side"], f["qty"], f["price"]) for f in got["fills"]] == [
        ("1", "BUY", 3, 41000.0), ("3", "SELL", 3, 41100.0)]  # 체결 0주(취소·미체결) 주문은 뺀다
    first = got["fills"][0]
    assert first["date"] == "2026-10-16" and first["time"] == "09:01:01" and first["code"] == "069500"
    assert first["amount"] == 123000 and first["name"] == "KODEX 200" and "inqr_ip_addr" not in json.dumps(got)
    assert got["summary"] == {"fees_est": 35, "ccld_amt": 246300}  # 마지막 쪽의 합계


def test_daily_fills_failure_is_none_not_partial(fake_ka):
    pages = [FakeResp(output1=[_row("1", "BUY", "069500", 3, 41000.0)], output2={}, header={"tr_cont": "F"},
                      ctx_area_fk100="a", ctx_area_nk100="b"),
             FakeResp(ok=False, msg_cd="EGW00201", msg1="초당 거래건수 초과")]
    fake_ka._state["responder"] = lambda url, tr, params: pages.pop(0)
    assert data_fetcher.get_daily_fills("demo", D2) is None


def test_daily_fills_stop_at_page_limit(fake_ka, monkeypatch, caplog):
    monkeypatch.setattr(data_fetcher, "DAILY_CCLD_MAX_PAGES", 3)
    fake_ka._state["responder"] = lambda url, tr, params: FakeResp(
        output1=[_row(str(len(fake_ka._state["calls"])), "BUY", "069500", 1, 100.0)], output2={},
        header={"tr_cont": "M"}, ctx_area_fk100="k", ctx_area_nk100="k")
    with caplog.at_level("WARNING"):
        got = data_fetcher.get_daily_fills("real", D2)
    assert len(got["fills"]) == 3 and len(fake_ka._state["calls"]) == 3 and "쪽" in caplog.text
    assert fake_ka._state["calls"][0]["tr_id"] == "TTTC8001R"


def test_daily_fills_without_rows(fake_ka):
    fake_ka._state["responder"] = lambda url, tr, params: FakeResp(output1=None, output2=None)
    assert data_fetcher.get_daily_fills("demo", D2) == {"fills": [], "summary": {"fees_est": 0, "ccld_amt": 0}}


def test_daily_fills_not_ready_or_broken(fake_ka, monkeypatch, caplog):
    monkeypatch.setattr(data_fetcher, "_assert_trenv_ready", lambda what: False)
    assert data_fetcher.get_daily_fills("demo", D2) is None and fake_ka._state["calls"] == []
    monkeypatch.setattr(data_fetcher, "_assert_trenv_ready", lambda what: True)

    def boom(url, tr, params):
        raise RuntimeError("bad body")

    fake_ka._state["responder"] = boom
    with caplog.at_level("ERROR"):
        assert data_fetcher.get_daily_fills("demo", D2) is None
    assert "체결 내역 조회 에러" in caplog.text
    fake_ka._state["responder"] = lambda url, tr, params: FakeResp(output1="bad")  # 목록이 아닌 응답 = 실패
    assert data_fetcher.get_daily_fills("demo", D2) is None


def test_pending_orders_follow_continuation_pages(fake_ka):
    open_row = {**_row("7", "BUY", "069500", 0, 0, "100000", 2), "rmn_qty": "2", "ord_orgno": "91234"}
    pages = [FakeResp(output1=[open_row], header={"tr_cont": "M"}, ctx_area_fk100="x", ctx_area_nk100="y"),
             FakeResp(output1=[{**open_row, "odno": "8"}], header={"tr_cont": "E"})]
    fake_ka._state["responder"] = lambda url, tr, params: pages.pop(0)
    df, ok = data_fetcher.get_pending_orders("demo")
    assert ok and list(df["order_no"]) == ["7", "8"] and list(df["unfilled_qty"]) == [2, 2]
    assert [c["params"]["CCLD_DVSN"] for c in fake_ka._state["calls"]] == ["02", "02"]


# =============================================================================
# 파일·대조
# =============================================================================

def _fill(day, t, side, code, qty, price, no=None, name=None):
    return {"date": day.isoformat(), "time": t, "order_no": no or t, "side": side, "code": code,
            "name": name or {"069500": "KODEX 200", "229200": "KODEX 코스닥150"}.get(code, code),
            "qty": qty, "price": float(price), "amount": int(qty * price)}


def _sell_event(day, code, pnl):
    return {"seq": 1, "ts": f"{day.isoformat()}T10:00:00", "kind": "order", "message": "초단타 매도 - 익절",
            "code": code, "ok": True, "side": "SELL", "pnl": pnl, "net_pct": 0.1}


def _write_events(root, day, rows):
    root.mkdir(parents=True, exist_ok=True)
    (root / f"events-{day.isoformat()}.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def test_write_fills_overwrites_atomically(tmp_path):
    fr.write_fills(tmp_path, D2, [_fill(D2, "09:00:00", "BUY", "069500", 1, 100)], {"fees_est": 1, "ccld_amt": 100})
    path = fr.write_fills(tmp_path, D2, [_fill(D2, "09:00:00", "BUY", "069500", 2, 100)], {"fees_est": 2, "ccld_amt": 200})
    rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]
    assert path.name == "fills-2026-10-16.jsonl" and [r["kind"] for r in rows] == ["fill", "summary"]
    assert rows[0]["qty"] == 2 and rows[1]["fees_est"] == 2 and not list(tmp_path.glob("*.tmp"))


def test_fifo_actual_vs_estimated_by_code(tmp_path):
    fills = [_fill(D2, "09:01:00", "BUY", "069500", 3, 10_000), _fill(D2, "09:02:00", "BUY", "069500", 2, 10_100),
             _fill(D2, "09:03:00", "SELL", "069500", 4, 10_200), _fill(D2, "09:04:00", "SELL", "069500", 1, 10_050),
             _fill(D2, "09:05:00", "BUY", "229200", 10, 1_000), _fill(D2, "09:06:00", "SELL", "229200", 10, 990)]
    amount = sum(f["amount"] for f in fills)
    fr.write_fills(tmp_path, D2, fills, {"fees_est": 100, "ccld_amt": amount})
    _write_events(tmp_path, D2, [_sell_event(D2, "069500", 640), _sell_event(D2, "069500", -40),
                                 _sell_event(D2, "229200", -130), {"kind": "order", "side": "BUY", "ok": True}])
    s = fr.fills_summary(tmp_path, days=1, end=D2)
    by = {r["code"]: r for r in s["by_code"]}
    k200, kq = by["069500"], by["229200"]
    assert (k200["buy_qty"], k200["sell_qty"], k200["gross"]) == (5, 5, 650)  # 3×200 + 1×100 + 1×(-50)
    assert kq["gross"] == -100 and kq["name"] == "KODEX 코스닥150"
    fee_k200 = round(100 * (3 * 10_000 + 2 * 10_100 + 4 * 10_200 + 10_050) / amount)
    assert k200["fees"] == fee_k200 and k200["net"] == 650 - fee_k200
    assert k200["est"] == 600 and k200["diff"] == k200["net"] - 600
    t = s["total"]
    assert t["gross"] == 550 and t["fees"] == 100 and t["net"] == 450 and t["est"] == 470 and t["diff"] == -20
    assert s["fill_days"] == 1 and s["missing_days"] == [] and s["unmatched_sell_qty"] == 0


def test_broken_fills_rows_are_skipped(tmp_path):
    tmp_path.mkdir(exist_ok=True)
    rows = [{"kind": "fill", **_fill(D2, "09:01:00", "BUY", "069500", 1, 10_000)},
            {"kind": "fill", **_fill(D2, "09:02:00", "SELL", "069500", 1, 10_050), "qty": "abc"},  # 숫자 아님 → 0주
            {"kind": "note", "text": "알 수 없는 줄"}, {"kind": "summary", "fees_est": "x"}]
    fills_file = fr.fills_path(tmp_path, D2)
    fills_file.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows) + "{잘린 줄\n",
                          encoding="utf-8")
    s = fr.fills_summary(tmp_path, days=1, end=D2)
    assert s["fill_count"] == 1 and s["by_code"][0]["buy_qty"] == 1 and s["total"]["fees"] == 0


def test_lots_carry_over_from_earlier_fills_file(tmp_path):
    fr.write_fills(tmp_path, D1, [_fill(D1, "15:00:00", "BUY", "069500", 2, 10_000)], {"fees_est": 0, "ccld_amt": 20_000})
    fr.write_fills(tmp_path, D2, [_fill(D2, "09:10:00", "SELL", "069500", 2, 10_100)], {"fees_est": 0, "ccld_amt": 20_200})
    s = fr.fills_summary(tmp_path, days=1, end=D2)  # 기간은 D2 하루지만 전날 매수 묶음을 이어 받는다
    row = s["by_code"][0]
    assert (row["buy_qty"], row["sell_qty"], row["gross"]) == (0, 2, 200) and s["unmatched_sell_qty"] == 0


def test_lookback_sells_consume_lots_first(tmp_path):
    fr.write_fills(tmp_path, D1, [_fill(D1, "09:00:00", "BUY", "069500", 3, 10_000),
                                  _fill(D1, "09:30:00", "BUY", "069500", 1, 11_000),
                                  _fill(D1, "10:00:00", "SELL", "069500", 2, 10_500)], {"fees_est": 0, "ccld_amt": 0})
    fr.write_fills(tmp_path, D2, [_fill(D2, "09:10:00", "SELL", "069500", 2, 10_200)], {"fees_est": 0, "ccld_amt": 0})
    row = fr.fills_summary(tmp_path, days=1, end=D2)["by_code"][0]
    assert row["gross"] == 200 + (-800)  # 남은 묶음: 10,000 1주 → +200, 11,000 1주 → -800 (전날 매도가 앞 묶음을 썼다)


def test_sell_without_known_buy_is_excluded_and_reported(tmp_path):
    fr.write_fills(tmp_path, D2, [_fill(D2, "09:10:00", "SELL", "069500", 3, 10_100)], {"fees_est": 0, "ccld_amt": 30_300})
    s = fr.fills_summary(tmp_path, days=1, end=D2)
    assert s["unmatched_sell_qty"] == 3 and s["by_code"][0]["gross"] == 0 and s["by_code"][0]["unmatched_sell_qty"] == 3
    assert any("매수 기록이 없는 매도 3주" in line for line in fr.render_fills_markdown(s))


def _write_overnight(root, day, rows):
    root.mkdir(parents=True, exist_ok=True)
    (root / f"overnight-{day.isoformat()}.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows) + "{잘린 줄\n", encoding="utf-8")


def test_fills_summary_excludes_overnight_codes(tmp_path):
    fills = [_fill(D2, "09:00:30", "SELL", "OVN", 10, 95_995), _fill(D2, "09:05:00", "BUY", "229200", 10, 1_000),
             _fill(D2, "09:06:00", "SELL", "229200", 10, 1_010), _fill(D2, "15:12:10", "BUY", "OVN", 10, 95_005)]
    amount = sum(f["amount"] for f in fills)
    fr.write_fills(tmp_path, D2, fills, {"fees_est": 1_000, "ccld_amt": amount})
    _write_overnight(tmp_path, D2, [{"kind": "order", "code": "OVN", "side": "SELL", "qty": 10, "price": 95_995}])
    s = fr.fills_summary(tmp_path, days=1, end=D2)
    assert [r["code"] for r in s["by_code"]] == ["229200"] and s["excluded"] == ["OVN"]
    assert s["by_code"][0]["fees"] == round(1_000 * 20_100 / amount)  # 수수료 몫은 그날 전체 거래대금 기준 그대로
    assert s["unmatched_sell_qty"] == 0 and s["fill_count"] == 2  # 전날 산 오버나잇 매도를 '짝 없는 매도'로 세지 않는다
    assert s["total"]["gross"] == 100
    assert any("오버나잇 종목 OVN" in line for line in fr.render_fills_markdown(s))


def test_overnight_codes_from_plans_orders_and_lookback(tmp_path):
    _write_overnight(tmp_path, D1, [{"kind": "buy_plan", "targets": {"AAA": 1}, "asks": {"BBB": 100}, "held": {"CCC": 0}},
                                    {"kind": "sell_plan", "held": {"DDD": 3}}, {"kind": "dry_order", "code": "EEE"},
                                    {"kind": "order"}, {"kind": "buy_plan", "targets": None}, {"kind": "result",
                                                                                             "sold": {"ZZZ": 1}}])
    assert fr.overnight_codes(tmp_path, [D1, D2]) == {"AAA", "BBB", "CCC", "DDD", "EEE"}
    fr.write_fills(tmp_path, D2, [_fill(D2, "09:00:00", "SELL", "AAA", 1, 100)], {"fees_est": 0, "ccld_amt": 100})
    s = fr.fills_summary(tmp_path, days=1, end=D2)  # 오버나잇 기록은 기간 앞(lookback) 날에만 있다
    assert s["by_code"] == [] and s["excluded"] == ["AAA", "BBB", "CCC", "DDD", "EEE"]
    assert fr.fills_summary(tmp_path / "none", days=1, end=D2)["excluded"] == []


def test_days_with_bot_sells_but_no_fills_are_listed(tmp_path):
    _write_events(tmp_path, D1, [_sell_event(D1, "069500", 100)])
    fr.write_fills(tmp_path, D2, [], {"fees_est": 0, "ccld_amt": 0})
    s = fr.fills_summary(tmp_path, days=2, end=D2)
    assert s["missing_days"] == ["2026-10-15"] and s["fill_days"] == 1
    assert any("체결 내역이 없는 날: 2026-10-15" in line for line in fr.render_fills_markdown(s))


def test_render_and_report_section(tmp_path):
    assert fr.render_fills_markdown(fr.fills_summary(tmp_path, days=1, end=D2)) == []  # 체결도 매도도 없으면 절 없음
    fr.write_fills(tmp_path, D2, [_fill(D2, "09:01:00", "BUY", "069500", 1, 10_000),
                                  _fill(D2, "09:02:00", "SELL", "069500", 1, 10_050)], {"fees_est": 3, "ccld_amt": 20_050})
    _write_events(tmp_path, D2, [_sell_event(D2, "069500", 40)])
    lines = fr.render_fills_markdown(fr.fills_summary(tmp_path, days=1, end=D2))
    text = "\n".join(lines)
    assert "## 실제 체결 대조" in text and "| KODEX 200 069500 | 1주 | 1주 | +50원 | 3원 | +47원 | +40원 | +7원 |" in text
    r = la.analyze(tmp_path, days=1, end=D2, shadow=True)
    assert r["fills"]["total"]["net"] == 47 and "## 실제 체결 대조" in la.render_markdown(r)


def test_close_summary_text():
    s = {"total": {"gross": 550, "fees": 100, "net": 450, "est": 470, "diff": -20}, "fill_count": 6,
         "unmatched_sell_qty": 0}
    assert fr.close_summary_text(s) == ("장 마감 체결 대조: 실제 손익 +450원 (수수료·세금 추정 100원 차감) / "
                                        "봇 추정 +470원 (차이 -20원) - 체결 6건")
    assert fr.close_summary_text({**s, "unmatched_sell_qty": 2}).endswith(" · 매수 기록 없는 매도 2주 제외")


# =============================================================================
# 세션 종료
# =============================================================================

def test_session_end_records_fills_report_and_summary(session, tmp_path):  # noqa: F811
    broker = session({"069500": LONG})
    assert asyncio.run(_run_session()) == "market_closed"
    assert [o[1] for o in broker.orders] == ["BUY", "SELL"]
    log_dir = tmp_path / "logs"
    today = date.today().isoformat()
    rows = [json.loads(x) for x in (log_dir / f"fills-{today}.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["side"] for r in rows if r["kind"] == "fill"] == ["BUY", "SELL"]
    report = (log_dir / "reports" / f"report-{today}.md").read_text(encoding="utf-8")
    assert "## 실제 체결 대조" in report
    msgs = [e["message"] for e in _events() if e["kind"] == "system"]
    assert any(m.startswith("장 마감 체결 대조: 실제 손익") for m in msgs)


def test_fills_failure_does_not_block_report(session, tmp_path, caplog):  # noqa: F811
    broker = session({"069500": LONG})
    broker.fills_ok = False
    with caplog.at_level("WARNING"):
        assert asyncio.run(_run_session()) == "market_closed"
    today = date.today().isoformat()
    assert not (tmp_path / "logs" / f"fills-{today}.jsonl").exists()
    assert (tmp_path / "logs" / "reports" / f"report-{today}.md").exists()
    assert "체결 내역을 받지 못했습니다" in caplog.text
    assert not any(e["message"].startswith("장 마감 체결 대조") for e in BOT_STATE.snapshot()["events"])


def test_record_fills_write_failure_is_reported(monkeypatch, caplog):
    def locked(*a, **k):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(fr, "write_fills", locked)
    with caplog.at_level("WARNING"):
        assert fr.record_fills("demo", lambda env, day: {"fills": [], "summary": {}}, D2) is False
    assert "체결 내역 파일을 쓰지 못했습니다" in caplog.text


def test_close_of_day_failure_still_ends_session(session, monkeypatch, caplog):  # noqa: F811
    session({"069500": LONG})

    def broken():
        raise RuntimeError("보고서 폴더 없음")

    monkeypatch.setattr(main, "close_of_day", broken)
    with caplog.at_level("ERROR", logger="main"):
        assert asyncio.run(_run_session()) == "market_closed"
    assert _events()[-1]["message"] == "세션 종료 (market_closed)" and "장 마감 정리" in caplog.text


def test_stopped_session_does_not_fetch_fills(session, monkeypatch):  # noqa: F811
    broker = session({"069500": LONG})
    called = []
    monkeypatch.setattr(data_fetcher, "get_daily_fills", lambda *a, **k: called.append(1))
    stop = asyncio.Event()
    broker.on_tick = lambda code, idx: stop.set() if idx == 10 else None
    assert asyncio.run(_run_session(stop)) == "stopped"
    assert called == []  # 장 중간 정지는 마감 대조를 하지 않는다 (다음 세션 마감 때 하루치를 다시 받는다)


@pytest.fixture(autouse=True)
def _clean_state():
    BOT_STATE.reset()
    yield
    BOT_STATE.reset()
