"""자산배분 상태 파일 (runtime/alloc_state.py) - 낙폭 고점·정지 상태·마지막 재조정."""

import json

import pytest

from strategy_builder.runtime.alloc_state import AllocState, default_path


def test_default_path_follows_env(tmp_path, monkeypatch):
    monkeypatch.setenv("ALLOC_STATE_PATH", str(tmp_path / "x.json"))
    assert default_path() == tmp_path / "x.json"
    monkeypatch.delenv("ALLOC_STATE_PATH")
    assert default_path().name == "alloc_state.demo.json"


def test_conftest_isolates_state_path():
    """테스트는 실제 config/ 에 쓰지 않는다 (conftest 가 임시 경로로 돌림)."""
    assert "config" not in default_path().parts[-2:]


def test_roundtrip_and_atomic_save(tmp_path):
    p = tmp_path / "s.json"
    s = AllocState(p).load()
    assert s.peak is None and not s.halted and s.last_rebalance is None and s.peak_news_enabled is None
    s.update_peak(1_000_000, "2026-10-21", True)
    s.mark_rebalanced("2026-10-21")
    s2 = AllocState(p).load()
    assert (s2.peak, s2.peak_date, s2.last_rebalance, s2.peak_news_enabled) == (
        1_000_000, "2026-10-21", "2026-10-21", True)
    assert not list(tmp_path.glob("*.tmp"))


def test_peak_only_goes_up(tmp_path):
    s = AllocState(tmp_path / "s.json")
    s.update_peak(1_000_000, "2026-10-20", False)
    s.update_peak(900_000, "2026-10-21", True)
    assert (s.peak, s.peak_date, s.peak_news_enabled) == (1_000_000, "2026-10-20", False)  # 고점을 안 바꾸면 설정도 그대로
    s.update_peak(1_100_000, "2026-10-22", True)
    assert (s.peak, s.peak_date, s.peak_news_enabled) == (1_100_000, "2026-10-22", True)


def test_drawdown_percent(tmp_path):
    s = AllocState(tmp_path / "s.json")
    assert s.drawdown(900_000) is None  # 고점 없음
    s.update_peak(1_000_000, "2026-10-21", False)
    assert s.drawdown(850_000) == pytest.approx(15.0)
    assert s.drawdown(1_050_000) == 0.0


def test_halt_and_resume(tmp_path):
    p = tmp_path / "s.json"
    s = AllocState(p)
    s.update_peak(1_000_000, "2026-10-20", True)
    s.halt("낙폭 -15.2%", "2026-10-21T14:00:00")
    s2 = AllocState(p).load()
    assert s2.halted and s2.halt_reason == "낙폭 -15.2%" and s2.halted_at == "2026-10-21T14:00:00"
    s2.resume(840_000, "2026-10-21", False)
    s3 = AllocState(p).load()
    assert not s3.halted and s3.peak == 840_000 and s3.halt_reason == "" and s3.peak_news_enabled is False


def test_rebase_peak_scales_and_saves(tmp_path):
    """고점 비례 조정 (뉴스 설정 전환으로 대상 종목이 바뀔 때) - 원자 저장, 고점이 없으면 그대로 없음."""
    p = tmp_path / "s.json"
    s = AllocState(p)
    s.rebase_peak(0.9, "2026-10-22", False)
    assert (s.peak, s.peak_date, s.peak_news_enabled) == (None, None, None) and not p.exists()  # 고점이 없으면 아무것도 안 함
    s.update_peak(1_100_000, "2026-10-20", True)
    s.rebase_peak(0.9, "2026-10-22", False)
    s2 = AllocState(p).load()
    assert (s2.peak, s2.peak_date, s2.peak_news_enabled) == (pytest.approx(990_000), "2026-10-22", False)
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("factor", [0.0, -1.0, float("nan"), float("inf")])
def test_rebase_peak_non_positive_clears(tmp_path, factor):
    """조정 뒤 고점이 양의 유한값이 아니면 고점을 비운다 (다음 측정값이 고점 - 0·음수 고점으로 낙폭을 재지 않게)."""
    p = tmp_path / "s.json"
    s = AllocState(p)
    s.update_peak(1_000_000, "2026-10-20", True)
    s.rebase_peak(factor, "2026-10-22", False)
    s2 = AllocState(p).load()
    assert (s.peak, s.peak_date, s.peak_news_enabled) == (None, None, None)
    assert (s2.peak, s2.peak_date, s2.peak_news_enabled) == (None, None, None)


def test_mark_peak_news_enabled_keeps_peak(tmp_path):
    """위성 보유가 없어 고점 값은 그대로 두고 '어떤 설정으로 잰 고점인지'만 바꾼다 - 고점이 없으면 아무것도 안 함."""
    p = tmp_path / "s.json"
    s = AllocState(p)
    s.mark_peak_news_enabled(True)
    assert s.peak_news_enabled is None and not p.exists()
    s.update_peak(1_000_000, "2026-10-20", True)
    s.mark_peak_news_enabled(False)
    s2 = AllocState(p).load()
    assert (s2.peak, s2.peak_date, s2.peak_news_enabled) == (1_000_000, "2026-10-20", False)


@pytest.mark.parametrize("data, flag", [
    ({"peak": 1_000_000, "peak_date": "2026-10-20"}, False),  # 기능 이전 파일: 위성 없이 잰 고점
    ({"peak": 1_000_000, "peak_news_enabled": None}, False),
    ({"peak": 1_000_000, "peak_news_enabled": "yes"}, False),  # 형식이 틀리면 없는 것과 같다
    ({"peak": 1_000_000, "peak_news_enabled": True}, True),
    ({"halted": False}, None),  # 고점이 없으면 설정도 없다
    ({"peak": None, "peak_news_enabled": True}, None),
])
def test_peak_news_flag_on_load(tmp_path, data, flag):
    """고점을 잰 뉴스 설정: 고점이 있는데 기록이 없으면(기능 이전 파일) False, 고점이 없으면 None."""
    p = tmp_path / "s.json"
    p.write_text(json.dumps(data), encoding="utf-8")
    assert AllocState(p).load().peak_news_enabled is flag


def test_broken_file_starts_empty(tmp_path, caplog):
    p = tmp_path / "s.json"
    p.write_text("{not json", encoding="utf-8")
    assert AllocState(p).load().peak is None
    p.write_text(json.dumps([1, 2]), encoding="utf-8")
    assert AllocState(p).load().peak is None
    p.write_text(json.dumps({"peak": "abc", "halted": "yes"}), encoding="utf-8")
    s = AllocState(p).load()
    assert s.peak is None and s.halted is False and s.peak_news_enabled is None


def test_save_failure_is_logged_not_raised(tmp_path, caplog):
    blocker = tmp_path / "f"
    blocker.write_text("x", encoding="utf-8")
    s = AllocState(blocker / "s.json")  # 부모가 파일이라 폴더를 만들 수 없음
    s.update_peak(1, "2026-10-21", False)
    assert "저장 실패" in caplog.text


def test_snapshot_dict(tmp_path):
    s = AllocState(tmp_path / "s.json")
    s.update_peak(10, "d", True)
    assert s.to_dict() == {"peak": 10.0, "peak_date": "d", "peak_news_enabled": True, "halted": False,
                           "halted_at": None, "halt_reason": "", "last_rebalance": None}
