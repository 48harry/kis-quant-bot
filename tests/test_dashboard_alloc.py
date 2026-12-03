"""대시보드 자산배분: 실전 확인 문구·/api/alloc·/api/alloc/resume·화면 (KIS 호출은 가짜)."""

from __future__ import annotations

import re

import pandas as pd
import pytest

import main
from strategy_builder.core import data_fetcher
from strategy_builder.runtime import BOT_STATE
from strategy_builder.runtime.alloc_state import AllocState
from tests.test_profiles import real_client  # noqa: F401 - 실전 대시보드 픽스처


def _settings(c) -> dict:
    return c.get("/api/settings").json()["settings"]


def test_real_switch_to_alloc_needs_phrase(real_client):  # noqa: F811
    body = {**_settings(real_client), "strategy": "alloc"}
    r = real_client.put("/api/settings", json=body)
    assert r.status_code == 400 and "자산배분 전환" in r.json()["detail"]
    assert r.headers.get("X-Error-Field") == "strategy"
    r = real_client.put("/api/settings", json={**body, "confirm": "자산배분 전환"})
    assert r.status_code == 200 and r.json()["settings"]["strategy"] == "alloc"
    assert any("자산배분 전환" in e["message"] for e in BOT_STATE.snapshot()["events"])
    # 이미 alloc 이면 다시 묻지 않는다
    assert real_client.put("/api/settings", json={**body, "alloc_band_pct": 4}).status_code == 200


def test_real_budget_raise_needs_phrase(real_client, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ALLOC_MAX_BUDGET", "2000000")
    body = {**_settings(real_client), "alloc_budget": 1_500_000}
    r = real_client.put("/api/settings", json=body)
    assert r.status_code == 400 and "예산 변경" in r.json()["detail"]
    assert r.headers.get("X-Error-Field") == "alloc_budget"
    assert real_client.put("/api/settings", json={**body, "confirm": "예산 변경"}).status_code == 200
    down = {**_settings(real_client), "alloc_budget": 500_000}
    assert real_client.put("/api/settings", json=down).status_code == 200  # 내리는 건 확인 불필요


def test_real_alloc_order_cap_raise_needs_cap_phrase(real_client):  # noqa: F811
    body = {**_settings(real_client), "alloc_max_order_amount": 500_000}
    r = real_client.put("/api/settings", json=body)
    assert r.status_code == 400 and "상한 변경" in r.json()["detail"]
    assert real_client.put("/api/settings", json={**body, "confirm": "상한 변경"}).status_code == 200


def test_multiple_phrases_comma_separated(real_client, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ALLOC_MAX_BUDGET", "2000000")
    body = {**_settings(real_client), "strategy": "alloc", "alloc_budget": 1_500_000}
    r = real_client.put("/api/settings", json={**body, "confirm": "자산배분 전환"})
    assert r.status_code == 400 and "예산 변경" in r.json()["detail"] and "자산배분 전환" in r.json()["detail"]
    r = real_client.put("/api/settings", json={**body, "confirm": "자산배분 전환, 예산 변경"})
    assert r.status_code == 200


def test_demo_needs_no_phrase(client):
    body = {**_settings(client), "strategy": "alloc", "alloc_budget": 50_000_000}
    assert client.put("/api/settings", json=body).status_code == 200


def test_real_switch_to_rotation_needs_confirm(real_client):  # noqa: F811
    base = {**_settings(real_client), "strategy": "alloc"}
    assert real_client.put("/api/settings", json={**base, "confirm": "자산배분 전환"}).status_code == 200
    body = {**base, "alloc_signal": "rotation"}
    r = real_client.put("/api/settings", json=body)
    assert r.status_code == 400 and "순환 전환" in r.json()["detail"]
    assert r.headers.get("X-Error-Field") == "alloc_signal"
    r = real_client.put("/api/settings", json={**body, "confirm": "순환 전환"})
    assert r.status_code == 200 and r.json()["settings"]["alloc_signal"] == "rotation"
    assert any("추세 순환" in e["message"] for e in BOT_STATE.snapshot()["events"])


def test_real_switch_back_from_rotation_no_confirm(real_client):  # noqa: F811
    base = {**_settings(real_client), "strategy": "alloc"}
    rot = {**base, "alloc_signal": "rotation", "confirm": "자산배분 전환, 순환 전환"}
    assert real_client.put("/api/settings", json=rot).status_code == 200
    assert real_client.put("/api/settings", json={**base, "alloc_signal": "ma120"}).status_code == 200


def test_demo_switch_to_rotation_no_confirm(client):
    body = {**_settings(client), "strategy": "alloc", "alloc_signal": "rotation"}
    assert client.put("/api/settings", json=body).status_code == 200


def test_get_alloc_reads_state_only(client, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("KIS 호출 금지")
    monkeypatch.setattr(data_fetcher, "get_holdings_checked", boom)
    BOT_STATE.update_alloc(plan={"last_bar": "2026-10-21"}, drawdown=3.2)
    st = AllocState()
    st.update_peak(1_000_000, "2026-10-20", True)
    a = client.get("/api/alloc").json()
    assert a["alloc"]["plan"]["last_bar"] == "2026-10-21" and a["alloc"]["drawdown"] == 3.2
    assert a["state"]["peak"] == 1_000_000 and a["state"]["halted"] is False
    assert a["state"]["peak_news_enabled"] is True
    assert client.get("/api/status").json()["bot"]["alloc"]["drawdown"] == 3.2


def _fake_alloc_account(monkeypatch, ok: bool = True) -> None:
    holdings = pd.DataFrame([{"stock_code": "069500", "quantity": 3, "eval_amount": 330_000},
                             {"stock_code": "229200", "quantity": 10, "eval_amount": 150_000}])
    monkeypatch.setattr(data_fetcher, "get_holdings_checked", lambda env, fresh=False: holdings if ok else None)
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: {"total_eval": 1_000_000})


def test_resume_requires_phrase_not_running_and_resets_peak(client, monkeypatch):
    st = AllocState()
    st.update_peak(2_000_000, "2026-10-01", True)
    st.halt("낙폭 16%", "2026-10-21T10:00:00")
    BOT_STATE.set_status("drawdown_halt", "낙폭 한도")
    assert client.post("/api/alloc/resume", json={"confirm": "no"}).status_code == 400
    _fake_alloc_account(monkeypatch, ok=False)
    assert client.post("/api/alloc/resume", json={"confirm": "재개"}).status_code == 503
    _fake_alloc_account(monkeypatch)
    r = client.post("/api/alloc/resume", json={"confirm": "재개"})
    assert r.status_code == 200 and r.json()["ok"]
    s = AllocState().load()
    assert s.halted is False and s.peak == 850_000  # 총평가 100만 − 대상 밖(229200) 15만
    assert s.peak_news_enabled is True  # 설정 기본(뉴스 켬)으로 잰 고점
    assert BOT_STATE.status == "stopped"
    assert any("자산배분 재개" in e["message"] for e in BOT_STATE.snapshot()["events"])


@pytest.mark.parametrize("news_enabled, peak", [(False, 960_000), (True, 1_000_000)])
def test_resume_peak_follows_news_setting(client, monkeypatch, news_enabled, peak):
    """재개 고점은 세션과 같은 대상 종목으로 - 뉴스 끔이면 보유 위성(449450)은 대상 밖이라 뺀다 (재개 직후 가짜 낙폭 방지).

    예전 고점을 반대 설정으로 쟀어도 재개는 고점을 새로 잡으므로 지금 설정으로 재고, 그 설정을 상태 파일에 남긴다
    (다음 세션이 그 설정에서 시작해 고점을 다시 조정하지 않게).
    """
    st = AllocState()
    st.update_peak(2_000_000, "2026-10-01", not news_enabled)
    st.halt("낙폭 16%", "2026-10-21T10:00:00")
    assert client.put("/api/settings", json={**_settings(client), "news_enabled": news_enabled}).status_code == 200
    holdings = pd.DataFrame([{"stock_code": "069500", "quantity": 3, "eval_amount": 330_000},
                             {"stock_code": "449450", "quantity": 4, "eval_amount": 40_000}])
    monkeypatch.setattr(data_fetcher, "get_holdings_checked", lambda env, fresh=False: holdings)
    monkeypatch.setattr(data_fetcher, "get_deposit", lambda env: {"total_eval": 1_000_000})
    r = client.post("/api/alloc/resume", json={"confirm": "재개"})
    s = AllocState().load()
    assert r.status_code == 200 and (s.peak, s.peak_news_enabled) == (peak, news_enabled)


def test_resume_refused_while_running(client, monkeypatch):
    async def fake_run_bot(stop_event, *, daily=False):
        await stop_event.wait()
        return "stopped"

    monkeypatch.setattr(main, "run_bot", fake_run_bot)
    client.post("/api/bot/start", json={})
    assert client.post("/api/alloc/resume", json={"confirm": "재개"}).status_code == 409
    client.post("/api/bot/stop")


def test_index_has_alloc_tab_panel_and_no_inline_code(client):
    html = client.get("/").text
    assert 'data-tab="alloc"' in html and 'id="allocPanel"' in html and 'value="alloc"' in html
    for name in ("alloc_assets", "alloc_signal", "alloc_budget", "alloc_max_order_amount", "alloc_dry_run",
                 "alloc_exec_time", "alloc_max_drawdown_pct"):
        assert f'name="{name}"' in html
    assert "scalp_no_entry_windows" not in html
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html) and " style=" not in html
    js = client.get("/static/app.js").text
    assert "renderAlloc" in js and "/api/alloc/resume" in js


def test_alloc_rotation_panel_node_check():
    """자산배분 표: rotation 이면 결정일·모멘텀·순위, 추세면 ●○ 그대로, 이름 이스케이프 (가짜 DOM)."""
    import shutil
    import subprocess
    from pathlib import Path

    if shutil.which("node") is None:
        pytest.skip("node 없음")
    here = Path(__file__).parent
    r = subprocess.run(["node", str(here / "js" / "alloc_rotation_check.js"),
                        str(here.parent / "dashboard" / "static" / "app.js")],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.strip() == "OK"


def test_rotation_ui_strings():
    """설정 선택지·안내 칸·저장 확인 문구가 화면 파일에 있다."""
    from pathlib import Path

    static = Path(__file__).parent.parent / "dashboard" / "static"
    html = (static / "index.html").read_text(encoding="utf-8")
    js = (static / "app.js").read_text(encoding="utf-8")
    assert 'value="rotation"' in html and 'id="allocRotationHint"' in html
    assert '"순환 전환"' in js and 'alloc_signal === "rotation"' in js
