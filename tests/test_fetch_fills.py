"""
지난 체결 내역 채우기 (scripts/fetch_fills.py) - 봇이 장 마감 대조를 하기 전 날들의 fills 파일을 받아 실제 vs 봇 추정을 본다.

예전 체결 조회 TR(VTTC8001R)은 모의에서 지난 날짜의 행을 주지 않아(합계만) 기본은 새 TR(0081R). 가짜 kis_auth 로만 확인.
"""

import json
from datetime import date

import dotenv
import pytest

from scripts import fetch_fills
from strategy_builder.core import data_fetcher


@pytest.fixture
def fake_fills(monkeypatch, fake_ka):
    calls = []
    data = {
        date(2026, 10, 1): {"fills": [{"date": "2026-10-01", "time": "09:01:00", "order_no": "1", "side": "BUY",
                                       "code": "069500", "name": "KODEX 200", "qty": 2, "price": 100.0, "amount": 200},
                                      {"date": "2026-10-01", "time": "10:00:00", "order_no": "2", "side": "SELL",
                                       "code": "069500", "name": "KODEX 200", "qty": 2, "price": 110.0, "amount": 220}],
                            "summary": {"fees_est": 2, "ccld_amt": 420}},
        date(2026, 10, 2): None,  # 조회 실패
    }

    def get(env, day=None, new_tr=None):
        calls.append((env, day, new_tr))
        return data.get(day, {"fills": [], "summary": {"fees_est": 0, "ccld_amt": 0}})

    monkeypatch.setattr(data_fetcher, "get_daily_fills", get)
    monkeypatch.setattr(fake_ka, "auth", lambda svr="prod", **k: True)
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)  # 실제 .env 를 읽지 않는다
    monkeypatch.setenv("KIS_ENV", "demo")  # 스크립트가 바꾸는 값을 테스트 뒤 되돌린다
    return calls


def test_backfills_weekdays_and_prints_comparison(fake_fills, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
    assert fetch_fills.main(["--env", "demo", "--start", "2026-10-01", "--end", "2026-10-05"]) == 1  # 10/2 실패
    days = [d for _, d, _ in fake_fills]
    assert days == [date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 5)]  # 주말(10/3·10/4) 건너뜀
    assert all(new is True for _, _, new in fake_fills)  # 기본 새 TR
    root = tmp_path / "logs"  # LOG_DIR 을 주면 그 폴더 그대로 (없으면 logs/<env>)
    rows = [json.loads(x) for x in (root / "fills-2026-10-01.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["kind"] for r in rows] == ["fill", "fill", "summary"]
    assert not (root / "fills-2026-10-05.jsonl").exists()  # 체결 없는 날은 파일을 만들지 않는다
    out = capsys.readouterr().out
    assert "2026-10-01: 체결 2건" in out and "2026-10-02: 조회 실패" in out and "2026-10-05: 체결 없음" in out
    assert "실제 손익 +18원" in out  # 20 - 수수료 2


def test_old_tr_option_and_auth_failure(fake_fills, fake_ka, tmp_path, monkeypatch):
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
    assert fetch_fills.main(["--start", "2026-10-01", "--end", "2026-10-01", "--tr", "old"]) == 0
    assert fake_fills[-1][2] is False
    monkeypatch.setattr(fake_ka, "auth", lambda svr="prod", **k: False)
    with pytest.raises(SystemExit, match="인증 실패"):
        fetch_fills.main(["--start", "2026-10-01"])


def test_bad_dates_rejected(fake_fills):
    with pytest.raises(SystemExit, match="날짜"):
        fetch_fills.main(["--start", "2026-13-01"])
    with pytest.raises(SystemExit, match="날짜"):
        fetch_fills.main(["--start", "2026-10-05", "--end", "2026-10-01"])
