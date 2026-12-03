"""대시보드 오버나잇: 실전 확인 문구·/api/overnight·/api/overnight/resume·설정 칸·카드 (KIS 호출 없음)."""

from __future__ import annotations

import dataclasses
import json
import re
import shutil
import subprocess
from datetime import date
from pathlib import Path

import pytest

import main
from dashboard.app import OVERNIGHT_CONFIRM, _guarded_changes
from strategy_builder.core import data_fetcher
from strategy_builder.runtime import BOT_STATE
from strategy_builder.runtime.logfiles import resolve_log_dir
from strategy_builder.runtime.overnight import OvernightState
from strategy_builder.runtime.settings import BotSettings
from tests.test_profiles import real_client  # noqa: F401 - 실전 대시보드 픽스처


def _settings(c) -> dict:
    return c.get("/api/settings").json()["settings"]


def _halted_state(cum: float = -50_000) -> OvernightState:
    """누적 cum 으로 낙폭 정지된 상태 파일 (테스트 격리 경로 - conftest OVERNIGHT_STATE_PATH)."""
    st = OvernightState().load()
    st.record_buy("102110", 1, 100_000)
    st.record_sell("102110", 1, 100_000 + cum, commission_pct=0.0, taxed=False)
    st.halt(f"누적 {cum:+,.0f}원, 고점 대비 5.0% ≥ 5%", "2026-10-30T09:05:00")
    return st


def test_guarded_changes_overnight():
    old = BotSettings()
    on = dataclasses.replace(old, overnight_enabled=True)
    assert OVERNIGHT_CONFIRM == "오버나잇 켜기"
    assert _guarded_changes(old, on) == [
        ("overnight_enabled", "오버나잇 켜기 (낮 초단타 + 밤 남은 돈 전체로 ETF, 다음 시작부터)", "오버나잇 켜기", True)]
    assert _guarded_changes(old, dataclasses.replace(old, overnight_budget=2_000_000)) == [
        ("overnight_budget", "오버나잇 예산 변경 1,000,000원 → 2,000,000원", "예산 변경", True)]
    assert _guarded_changes(old, dataclasses.replace(old, overnight_budget=500_000)) == [
        ("overnight_budget", "오버나잇 예산 변경 1,000,000원 → 500,000원", "예산 변경", False)]  # 내리면 이벤트만
    assert _guarded_changes(on, old) == []  # 끄기는 확인 없음
    assert _guarded_changes(on, dataclasses.replace(on, overnight_dry_run=False)) == []  # dry run 끄기는 '오버나잇 켜기'로 이미 확인


def test_put_settings_real_enable_overnight_needs_phrase(real_client):  # noqa: F811
    body = {**_settings(real_client), "overnight_enabled": True}
    r = real_client.put("/api/settings", json=body)
    assert r.status_code == 400 and "'오버나잇 켜기'" in r.json()["detail"]
    assert r.headers.get("X-Error-Field") == "overnight_enabled"
    r = real_client.put("/api/settings", json={**body, "confirm": "오버나잇 켜기"})
    assert r.status_code == 200 and r.json()["settings"]["overnight_enabled"] is True
    assert any("오버나잇 켜기" in e["message"] for e in BOT_STATE.snapshot()["events"])
    assert real_client.put("/api/settings", json={**body, "overnight_dry_run": False}).status_code == 200  # 이미 켜짐


def test_put_settings_real_overnight_budget_raise_needs_phrase(real_client, monkeypatch):  # noqa: F811
    monkeypatch.setenv("OVERNIGHT_MAX_BUDGET", "2000000")
    body = {**_settings(real_client), "overnight_budget": 1_500_000}
    r = real_client.put("/api/settings", json=body)
    assert r.status_code == 400 and "예산 변경" in r.json()["detail"]
    assert r.headers.get("X-Error-Field") == "overnight_budget"
    assert real_client.put("/api/settings", json={**body, "confirm": "예산 변경"}).status_code == 200
    down = {**_settings(real_client), "overnight_budget": 500_000}
    assert real_client.put("/api/settings", json=down).status_code == 200  # 내리는 건 확인 불필요


def test_demo_overnight_needs_no_phrase(client):
    body = {**_settings(client), "overnight_enabled": True, "overnight_budget": 50_000_000}
    r = client.put("/api/settings", json=body)
    assert r.status_code == 200 and r.json()["settings"]["overnight_budget"] == 50_000_000


def test_get_overnight_reads_state_and_snapshot(client, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("KIS 호출 금지")

    monkeypatch.setattr(data_fetcher, "get_holdings_checked", boom)
    monkeypatch.setattr(data_fetcher, "get_orderbook", boom)
    BOT_STATE.update_overnight(cum_pnl=1_234, halted=False, codes=["102110"])
    OvernightState().load().record_buy("102110", 10, 950_050)
    a = client.get("/api/overnight").json()
    assert a["overnight"]["cum_pnl"] == 1_234 and a["overnight"]["codes"] == ["102110"]
    assert a["state"]["qty"] == {"102110": 10} and a["state"]["halted"] is False and a["state"]["broken"] is False
    assert client.get("/api/status").json()["bot"]["overnight"]["cum_pnl"] == 1_234


async def _fake_run_bot(stop_event, *, daily=False):
    await stop_event.wait()
    return "stopped"


def test_resume_overnight_phrase_running_and_success(client, monkeypatch):
    _halted_state(-50_000)
    BOT_STATE.update_overnight(halted=True, halt_reason="낙폭", cum_pnl=-50_000, peak_pnl=0, drawdown=5.0)
    assert client.post("/api/overnight/resume", json={"confirm": "no"}).status_code == 400
    monkeypatch.setattr(main, "run_bot", _fake_run_bot)
    client.post("/api/bot/start", json={})
    r = client.post("/api/overnight/resume", json={"confirm": "재개"})
    assert r.status_code == 409 and "정지한 뒤" in r.json()["detail"]
    client.post("/api/bot/stop")
    r = client.post("/api/overnight/resume", json={"confirm": "재개"})
    assert r.status_code == 200 and r.json()["ok"]
    assert r.json()["message"] == "오버나잇을 재개했습니다 (누적 -50,000원을 새 고점으로). 봇을 시작하세요"
    s = OvernightState().load()
    assert s.halted is False and s.halt_reason == "" and s.peak_pnl == -50_000 and s.cum_pnl == -50_000
    snap = BOT_STATE.snapshot()
    assert snap["overnight"]["halted"] is False and snap["overnight"]["drawdown"] == 0.0  # 카드·재개 버튼이 바로 바뀐다
    ev = [e for e in snap["events"] if "오버나잇 재개" in e["message"]]
    assert len(ev) == 1 and "-50,000원" in ev[0]["message"]
    rows = [json.loads(x) for x in (resolve_log_dir() / f"overnight-{date.today().isoformat()}.jsonl")
            .read_text(encoding="utf-8").splitlines()]
    assert [(x["kind"], x["peak_pnl"]) for x in rows] == [("resume", -50_000)]
    assert rows[0]["reason"].startswith("누적 -50,000원") and "ts" in rows[0]


def test_resume_overnight_not_halted_or_unsaved_409(client, monkeypatch):
    OvernightState().load().record_buy("102110", 1, 100_000)  # 정지 아님
    r = client.post("/api/overnight/resume", json={"confirm": "재개"})
    assert r.status_code == 409 and "정지돼 있지 않습니다" in r.json()["detail"]
    _halted_state(-50_000)

    def unsaved(self):
        raise OSError("disk full")

    monkeypatch.setattr(OvernightState, "resume", unsaved)
    r = client.post("/api/overnight/resume", json={"confirm": "재개"})
    assert r.status_code == 409 and "저장하지 못해" in r.json()["detail"] and "disk full" in r.json()["detail"]
    assert OvernightState().load().halted is True


def test_resume_overnight_record_write_failure_still_resumes(client, monkeypatch):
    import dashboard.controller as controller

    class BrokenWriter:
        """기록 쓰기가 실패하는 기록기."""

        def __init__(self, *a, **k) -> None:
            self.closed = False

        def write_line(self, line: str) -> None:
            raise OSError("read-only")

        def close(self) -> None:
            self.closed = True

    _halted_state(-50_000)
    monkeypatch.setattr(controller, "DailyJsonlWriter", BrokenWriter)
    r = client.post("/api/overnight/resume", json={"confirm": "재개"})
    assert r.status_code == 200 and OvernightState().load().halted is False  # 상태 파일이 기준 - 기록 실패는 경고만


def test_resume_overnight_broken_state_409(client):
    path = OvernightState().path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{oops", encoding="utf-8")
    r = client.post("/api/overnight/resume", json={"confirm": "재개"})
    assert r.status_code == 409
    assert r.json()["detail"] == "상태 파일이 깨져 재개할 수 없습니다 - 파일을 고치거나 지우세요"
    assert path.read_text(encoding="utf-8") == "{oops"  # 깨진 파일을 덮지 않는다
    assert not (resolve_log_dir() / f"overnight-{date.today().isoformat()}.jsonl").exists()


def test_index_has_overnight_fields_card_and_no_inline_code(client):
    html = client.get("/").text
    assert 'id="overnightPanel"' in html and 'id="btnOvernightResume"' in html and 'id="overnightBody"' in html
    scalp_tab = html[html.index('data-panel="scalp"'):html.index('data-panel="fine"')]
    block = re.search(r'<fieldset[^>]*data-when="scalp"[^>]*>\s*<legend>오버나잇</legend>(.*?)</fieldset>', scalp_tab, re.S)
    assert block, "초단타 탭에 '오버나잇' 칸"
    for name in ("overnight_enabled", "overnight_codes", "overnight_budget", "overnight_max_drawdown_pct",
                 "overnight_dry_run"):
        assert f'name="{name}"' in block.group(1)
    assert "오버나잇 종목을 손으로 들지 마세요" in block.group(1)
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html) and " style=" not in html
    js = client.get("/static/app.js").text
    for lst, names in (("INT_FIELDS", ["overnight_budget"]), ("FLOAT_FIELDS", ["overnight_max_drawdown_pct"]),
                       ("STR_FIELDS", ["overnight_codes"]), ("BOOL_FIELDS", ["overnight_enabled", "overnight_dry_run"])):
        got = re.search(rf"const {lst} = \[(.*?)\];", js, re.S).group(1)
        assert all(f'"{n}"' in got for n in names), lst
    assert "/api/overnight/resume" in js and '"오버나잇 켜기"' in js and "overnight_budget > (old.overnight_budget" in js


@pytest.mark.skipif(shutil.which("node") is None, reason="node 가 없어 화면 코드를 돌려 보지 못함")
def test_overnight_panel_node_check():
    """오버나잇 카드·칩: 정지면 재개 버튼(봇 정지 중일 때만)·사유, dry run·깨짐 칩, 꺼짐이면 숨김, 이름 이스케이프 (가짜 DOM)."""
    here = Path(__file__).parent
    r = subprocess.run(["node", str(here / "js" / "overnight_panel_check.js"),
                        str(here.parent / "dashboard" / "static" / "app.js")],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.strip() == "OK"
