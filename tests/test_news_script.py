"""뉴스 스탠스 CLI (scripts/news_stance.py) 테스트 - write(검증 → 저장)·show(상태·세기·미리보기).

모든 경로(스탠스 파일·끄기 상태·이력·로그 폴더)는 conftest 가 임시 폴더로 돌리고, 시계는 가짜(2026-10-23 금 09:30 서울)다.
KIS 호출은 없고, 실제 .env 도 읽지 않는다.
"""

from __future__ import annotations

import gzip
import io
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from scripts import news_stance as cli
from strategy_builder.runtime import logfiles
from strategy_builder.runtime import profile as profile_mod
from strategy_builder.runtime.logfiles import resolve_log_dir
from strategy_builder.runtime.news_stance import NewsStanceStore, news_log_dir, stance_path
from strategy_builder.strategies import news as news_mod
from strategy_builder.strategies.news import SEOUL, NewsLimits, adjust_weights, describe_tilt
from tests.news_samples import sample_event, sample_stance

ROOT = Path(__file__).resolve().parents[1]
REAL_NOW = cli._now  # 픽스처가 가짜 시계로 바꾸기 전의 진짜 함수
FRI_MORNING = datetime(2026, 10, 23, 9, 30, tzinfo=SEOUL)  # 샘플 스탠스(09:14:05 작성)보다 뒤인 금요일 아침

# 기본 4종목 균등 비중 + 이름 (자산배분 계획 줄의 weights·names)
BASE_WEIGHTS = {"069500": 0.25, "143850": 0.25, "133690": 0.25, "132030": 0.25}
BASE_NAMES = {"069500": "KODEX 200", "143850": "S&P500(H)", "133690": "나스닥100", "132030": "골드"}


@pytest.fixture(autouse=True)
def _setup(monkeypatch, tmp_path):
    """시계를 금요일 아침으로 고정하고, 실제 .env·계좌 설정 파일을 읽지 않고, KIS_ENV 를 되돌릴 수 있게 한다."""
    import dotenv

    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)
    monkeypatch.setattr(cli, "_now", lambda: FRI_MORNING)
    monkeypatch.setenv("KIS_ENV", "demo")  # main() 이 바꾸는 값을 테스트 뒤 되돌린다
    # 계좌 설정 파일(config/bot_settings.<env>.json)은 실제 것이 아니라 빈 임시 프로젝트 폴더에서 찾는다
    monkeypatch.setattr(profile_mod, "PROJECT_ROOT", tmp_path / "project")


def _draft(tmp_path: Path, raw: Any = None, name: str = "draft.json") -> Path:
    """초안 파일을 만든다 (raw 가 None 이면 샘플 스탠스)."""
    p = tmp_path / name
    p.write_text(json.dumps(sample_stance() if raw is None else raw, ensure_ascii=False), encoding="utf-8")
    return p


def _save(tmp_path: Path, raw: Any = None) -> str:
    """write 로 스탠스를 저장한다 (성공해야 한다). 저장된 파일 내용을 돌려준다."""
    assert cli.main(["write", str(_draft(tmp_path, raw))]) == 0
    return stance_path().read_text(encoding="utf-8")


def _alloc_file(day: str, rows: List[Any], gz: bool = False) -> Path:
    """현재 로그 폴더(LOG_DIR)에 alloc-날짜.jsonl 을 쓴다. rows 의 문자열은 그대로, 나머지는 JSON 한 줄로."""
    folder = resolve_log_dir()
    folder.mkdir(parents=True, exist_ok=True)
    text = "".join((r if isinstance(r, str) else json.dumps(r, ensure_ascii=False)) + "\n" for r in rows)
    path = folder / (f"alloc-{day}.jsonl.gz" if gz else f"alloc-{day}.jsonl")
    if gz:
        path.write_bytes(gzip.compress(text.encode("utf-8")))
    else:
        path.write_text(text, encoding="utf-8")
    return path


def _plan_row(day: str = "2026-10-22", weights: Optional[Dict[str, float]] = None,
              names: Optional[Dict[str, str]] = None, **extra: Any) -> Dict[str, Any]:
    """자산배분 계획 줄 (alloc_runner 가 쓰는 모양)."""
    return {"ts": f"{day}T09:01:00", "kind": "plan", "day": day,
            "weights": BASE_WEIGHTS if weights is None else weights,
            "names": BASE_NAMES if names is None else names, **extra}


def _show(capsys, *args: str) -> str:
    """show 를 실행해 (종료 0 확인) 표준출력을 돌려준다 (앞서 `_save` 가 낸 출력은 버린다)."""
    capsys.readouterr()
    assert cli.main(["show", *args]) == 0
    return capsys.readouterr().out


# =============================================================================
# write
# =============================================================================

def test_write_ok_prints_summary(tmp_path, capsys):
    p = _draft(tmp_path)
    assert cli.main(["write", str(p)]) == 0
    out = capsys.readouterr()
    assert "사건 1건" in out.out and "지정학 +" in out.out and "유가 +" in out.out
    assert out.err == ""
    saved = json.loads(stance_path().read_text(encoding="utf-8"))
    assert saved["version"] == 1 and saved["events"][0]["id"] == "mideast"
    history = news_log_dir() / "stance-2026-10-23.jsonl"  # 이력 한 줄 (저장 날짜 = 가짜 시계의 날짜)
    assert len(history.read_text(encoding="utf-8").splitlines()) == 1


def test_write_prints_alloc_intensities(tmp_path, capsys):
    """저장 요약의 요인 세기는 자산배분 G (지속성 가중) - 뉴스 스탠스는 자산배분 전용이다 (2026-10-29)."""
    day = sample_stance(events=[sample_event(persistence={"grade": "day", "why": "하루짜리"})])
    assert cli.main(["write", str(_draft(tmp_path, day))]) == 0
    assert "요인 세기(자산배분) 지정학 +0.6, 유가 +0.6" in capsys.readouterr().out  # 1.95 × 하루짜리 0.3


def test_write_summary_counts_active_events(tmp_path, capsys):
    resolved = sample_event(id="done", status="resolved", evidence=[])
    assert cli.main(["write", str(_draft(tmp_path, sample_stance(events=[sample_event(), resolved])))]) == 0
    assert "사건 2건 (진행 중 1건)" in capsys.readouterr().out


def test_write_rejects_with_exit_2(tmp_path, capsys):
    bad = sample_stance(events=[sample_event(factors={"oil": 3})])
    assert cli.main(["write", str(_draft(tmp_path, bad))]) == 2
    out = capsys.readouterr()
    assert out.err.startswith("거부: ") and "factors" in out.err
    assert out.out == ""
    assert not stance_path().exists()  # 거부되면 아무것도 쓰지 않는다
    assert not news_log_dir().exists()


def test_write_accepts_utf8_bom(tmp_path):
    p = tmp_path / "d.json"
    p.write_bytes(b"\xef\xbb\xbf" + json.dumps(sample_stance(), ensure_ascii=False).encode("utf-8"))
    assert cli.main(["write", str(p)]) == 0
    assert stance_path().exists()


def test_write_source_override(tmp_path):
    p = _draft(tmp_path)
    assert cli.main(["write", str(p), "--source", "manual"]) == 0
    assert json.loads(stance_path().read_text(encoding="utf-8"))["source"] == "manual"
    assert json.loads(p.read_text(encoding="utf-8"))["source"] == "scheduled"  # 초안 파일은 건드리지 않는다


def test_write_keeps_draft_source_without_flag(tmp_path):
    _save(tmp_path, sample_stance(source="manual"))
    assert json.loads(stance_path().read_text(encoding="utf-8"))["source"] == "manual"


def test_write_rejects_unknown_source_flag(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["write", str(_draft(tmp_path)), "--source", "bot"])
    assert exc.value.code == 2  # argparse 가 막는다
    assert "invalid choice" in capsys.readouterr().err


def test_write_bad_json_exits_2(tmp_path, capsys):
    p = tmp_path / "broken.json"
    p.write_text('{"version": 1,', encoding="utf-8")
    assert cli.main(["write", str(p)]) == 2
    err = capsys.readouterr().err
    assert err.startswith("거부: ") and "JSON" in err
    assert not stance_path().exists()


def test_write_non_utf8_draft_exits_2(tmp_path, capsys):
    p = tmp_path / "cp949.json"
    p.write_bytes('{"summary": "한글"}'.encode("cp949"))
    assert cli.main(["write", str(p)]) == 2
    assert capsys.readouterr().err.startswith("거부: ")


def test_write_absurdly_nested_json_exits_2(tmp_path, capsys):
    p = tmp_path / "deep.json"
    p.write_text("[" * 200_000, encoding="utf-8")  # json.loads 가 RecursionError 를 낸다
    assert cli.main(["write", str(p)]) == 2
    assert capsys.readouterr().err.startswith("거부: 초안이 올바른 JSON")


def test_write_missing_file_exits_2(tmp_path, capsys):
    p = tmp_path / "nope.json"
    assert cli.main(["write", str(p)]) == 2
    assert capsys.readouterr().err == f"거부: 초안 파일을 찾을 수 없음: {p}\n"


def test_write_unreadable_draft_exits_2(tmp_path, capsys):
    """초안 자리에 폴더가 있으면 읽을 수 없다 - 저장 실패(1)가 아니라 초안 문제(2)."""
    assert cli.main(["write", str(tmp_path)]) == 2
    assert capsys.readouterr().err.startswith("거부: 초안 파일을 읽지 못했습니다")


@pytest.mark.parametrize("text", ["[]", '"문자열"', "3", "null"])
def test_write_non_object_draft_exits_2(tmp_path, capsys, text):
    p = tmp_path / "odd.json"
    p.write_text(text, encoding="utf-8")
    assert cli.main(["write", str(p), "--source", "manual"]) == 2  # --source 를 덮어쓸 객체가 아니어도 죽지 않는다
    assert "객체여야" in capsys.readouterr().err


def test_write_other_exception_is_rejection(tmp_path, capsys):
    """StanceError 가 아닌 예외(터무니없는 연도의 OverflowError)도 거부(2)이고 이름과 값 확인 안내가 붙는다."""
    far = "9999-12-31T23:59:59+09:00"
    raw = sample_stance(created_at=far, window={"start": "9999-12-31T00:00:00+09:00", "end": far})
    assert cli.main(["write", str(_draft(tmp_path, raw))]) == 2
    err = capsys.readouterr().err
    assert err.startswith("거부: ") and "OverflowError" in err and "값" in err
    assert not stance_path().exists()


def test_write_oserror_on_save_exits_1(tmp_path, capsys, monkeypatch):
    blocker = tmp_path / "blocker"
    blocker.write_text("파일", encoding="utf-8")  # 부모 자리가 파일이라 폴더를 만들 수 없다
    monkeypatch.setenv("NEWS_STANCE_PATH", str(blocker / "stance.json"))
    assert cli.main(["write", str(_draft(tmp_path))]) == 1
    err = capsys.readouterr().err
    assert err.startswith("저장 실패: ") and "거부" not in err


def test_write_oserror_message_is_verbatim(tmp_path, capsys, monkeypatch):
    def boom(raw, **kw):
        raise OSError("디스크가 가득 찼습니다")

    monkeypatch.setattr(cli, "write_stance", boom)
    assert cli.main(["write", str(_draft(tmp_path))]) == 1
    assert capsys.readouterr().err == "저장 실패: 디스크가 가득 찼습니다\n"


def test_write_passes_clock_to_validation(tmp_path):
    """created_at 이 미래인지는 스크립트의 시계로 본다 (가짜 시계 09:30 보다 10분 뒤 작성이면 거부)."""
    raw = sample_stance(created_at="2026-10-23T09:40:00+09:00")
    assert cli.main(["write", str(_draft(tmp_path, raw))]) == 2


# =============================================================================
# show --json
# =============================================================================

def test_show_json_none(capsys):
    assert json.loads(_show(capsys, "--json")) == {"status": "none", "reason": ""}


def test_show_json_active_prints_stored_text(tmp_path, capsys):
    stored = _save(tmp_path)
    out = _show(capsys, "--json")
    assert out == stored  # 저장된 내용 그대로 (줄바꿈 하나 더 붙지 않는다)
    assert json.loads(out)["events"][0]["title"] == "이스라엘-이란 무력 충돌 확대"


def test_show_json_adds_final_newline_when_missing(tmp_path, capsys):
    _save(tmp_path)
    stance_path().write_text(stance_path().read_text(encoding="utf-8").rstrip("\n"), encoding="utf-8")
    out = _show(capsys, "--json")
    assert out.endswith("}\n") and not out.endswith("\n\n")


def test_show_json_invalid_reports_reason(capsys):
    stance_path().parent.mkdir(parents=True, exist_ok=True)
    stance_path().write_text("{깨진 파일", encoding="utf-8")
    data = json.loads(_show(capsys, "--json"))
    assert data["status"] == "invalid" and "JSON" in data["reason"]


def test_show_json_stale_still_prints_file(tmp_path, capsys, monkeypatch):
    stored = _save(tmp_path)
    monkeypatch.setattr(cli, "_now", lambda: datetime(2026, 11, 9, 9, 30, tzinfo=SEOUL))  # 평일 5일 넘게 뒤
    assert _show(capsys, "--json") == stored  # 스탠스가 있으면 상태가 stale 이어도 내용을 보여 준다


def test_show_json_falls_back_when_file_vanishes(tmp_path, capsys, monkeypatch):
    _save(tmp_path)
    monkeypatch.setattr(cli, "_stance_text", lambda path: None)  # 읽은 직후 파일이 사라진 경우
    assert json.loads(_show(capsys, "--json"))["status"] == "active"


def test_stance_text_none_when_unreadable(tmp_path):
    assert cli._stance_text(tmp_path / "nope.json") is None
    assert cli._stance_text(tmp_path) is None  # 폴더


# =============================================================================
# show (사람이 읽는 출력)
# =============================================================================

def test_show_text_without_file(capsys):
    out = _show(capsys)
    assert "상태: 없음 (none)" in out
    assert "자산배분: 없음" in out
    assert "초단타" not in out  # 초단타는 뉴스 스탠스를 쓰지 않는다 (2026-10-29 - 시장 스탠스)
    assert "(지금은 적용 안 됨 - none) 미리보기(demo): 계획 기록 없음" in out
    assert "작성:" not in out and "사유:" not in out


def test_show_text_active_no_plan(tmp_path, capsys):
    _save(tmp_path)
    out = _show(capsys)
    assert "상태: 적용 중 (active)" in out
    assert "작성: 2026-10-23 09:14 · 출처 scheduled · 사건 1건" in out
    assert "자산배분: 지정학 +" in out and "초단타" not in out
    assert "미리보기(demo): 계획 기록 없음" in out
    assert "지금은 적용 안 됨" not in out
    assert len(out.splitlines()) <= 10


def test_show_preview_uses_last_plan(tmp_path, capsys):
    _save(tmp_path)
    _alloc_file("2026-10-22", [_plan_row()])
    out = _show(capsys)
    line = next(x for x in out.splitlines() if x.startswith("미리보기("))
    assert line.startswith("미리보기(demo): ")
    assert "골드 +" in line and "KODEX 200 -" in line and "PLUS K방산" in line  # 이름은 계획 줄의 names, 위성은 이름표
    assert line.endswith("(계획 2026-10-22 기준)")
    assert len(out.splitlines()) <= 10


def test_show_preview_uses_plan_signal(tmp_path, capsys):
    """plan 행의 signal(없으면 params.signal)이 rotation 이면 현금을 만들지 않는 조정으로 미리본다."""
    _save(tmp_path, sample_stance(events=[sample_event(factors={"us_market": -1})]))
    half = {"069500": 0.5, "143850": 0.5, "133690": 0.0, "132030": 0.0}
    _alloc_file("2026-10-22", [_plan_row(weights=half, signal="rotation")])
    out = _show(capsys)
    assert "+1.0%p" in out and "-3.9%p" not in out
    _alloc_file("2026-10-22", [_plan_row(weights=half, params={"signal": "rotation"})])  # 예전 기록
    assert "+1.0%p" in _show(capsys)
    _alloc_file("2026-10-22", [_plan_row(weights=half)])
    assert "-3.9%p" in _show(capsys)


def test_show_preview_matches_adjust_weights(tmp_path, capsys):
    """미리보기는 봇이 쓸 함수 그대로의 결과다 (한도는 기본 NewsLimits)."""
    _save(tmp_path)
    _alloc_file("2026-10-22", [_plan_row()])
    view = NewsStanceStore(now=lambda: FRI_MORNING).view(True)
    core, sats = adjust_weights(BASE_WEIGHTS, view.alloc, NewsLimits())
    expected = describe_tilt(BASE_WEIGHTS, core, sats, BASE_NAMES)
    assert f"미리보기(demo): {expected} (계획 2026-10-22 기준)" in _show(capsys)


def test_show_preview_last_row_of_newest_file_wins(tmp_path, capsys):
    _save(tmp_path)
    _alloc_file("2026-10-21", [_plan_row("2026-10-21", names={**BASE_NAMES, "132030": "옛골드"})])
    _alloc_file("2026-10-22", [_plan_row("2026-10-22", names={**BASE_NAMES, "132030": "첫골드"}),
                               _plan_row("2026-10-22", names={**BASE_NAMES, "132030": "새골드"})])
    out = _show(capsys)
    assert "새골드 +" in out and "첫골드" not in out and "옛골드" not in out


def test_show_preview_skips_files_without_usable_plan(tmp_path, capsys):
    _save(tmp_path)
    _alloc_file("2026-10-20", [_plan_row("2026-10-20")])
    _alloc_file("2026-10-21", ["", "이건 JSON 이 아님", "[1, 2]", json.dumps({"kind": "plan_failed", "reason": "x"}),
                               json.dumps({"kind": "plan", "weights": {}}),
                               json.dumps({"kind": "plan", "weights": [1]}),
                               json.dumps({"kind": "plan", "weights": {"069500": "많이"}}),
                               json.dumps({"kind": "plan", "weights": {"069500": True}}),
                               '{"kind": "plan", "weights": {"069500": NaN}}',
                               json.dumps({"kind": "stance", "weights": BASE_WEIGHTS})])
    (resolve_log_dir() / "alloc-2026-10-22.jsonl").mkdir()  # 읽을 수 없는 파일(폴더)도 건너뜀
    out = _show(capsys)
    assert "골드 +" in out and "(계획 2026-10-20 기준)" in out


def test_show_preview_without_usable_plan(tmp_path, capsys):
    _save(tmp_path)
    _alloc_file("2026-10-22", [json.dumps({"kind": "plan", "weights": {}})])
    assert "미리보기(demo): 계획 기록 없음" in _show(capsys)


def test_show_preview_reads_gz_and_tolerates_odd_names(tmp_path, capsys):
    _save(tmp_path)
    _alloc_file("2026-10-22", [_plan_row(names=["이름 아님"])], gz=True)  # names 가 dict 가 아니면 코드를 쓴다
    out = _show(capsys)
    assert "132030 +" in out and "(계획 2026-10-22 기준)" in out


def test_show_preview_plan_without_day(tmp_path, capsys):
    _save(tmp_path)
    row = _plan_row()
    del row["day"]
    _alloc_file("2026-10-22", [row])
    line = next(x for x in _show(capsys).splitlines() if x.startswith("미리보기("))
    assert "골드 +" in line and "기준)" not in line


def test_show_preview_check_failure_keeps_base(tmp_path, capsys, monkeypatch):
    """봇은 조정 결과가 한도 검사를 못 넘으면 기본 비중으로 재조정한다 - 미리보기도 그렇게 알린다."""
    _save(tmp_path)
    _alloc_file("2026-10-22", [_plan_row()])

    def fail(*a, **k):
        raise ValueError("위성 합계 0.2000 이 상한 0.1000 을 넘습니다")

    monkeypatch.setattr(news_mod, "check_adjusted", fail)  # 봇과 같은 stance_weights 경로 (news.py 의 검사)
    out = _show(capsys)
    assert "미리보기(demo): 한도 검사 실패 - 기본 비중 그대로 (위성 합계 0.2000 이 상한 0.1000 을 넘습니다)" in out
    assert "골드 +" not in out


def test_show_not_active_prefixes_preview(tmp_path, capsys):
    _save(tmp_path)
    _alloc_file("2026-10-22", [_plan_row()])
    override = Path(os.environ["NEWS_OVERRIDE_PATH"])
    override.write_text(json.dumps({"day": "2026-10-23", "disabled": True}), encoding="utf-8")  # 오늘 끔
    out = _show(capsys)
    assert "상태: 오늘 끔 (disabled_today)" in out
    assert "작성: 2026-10-23 09:14" in out  # 꺼져 있어도 내용은 읽어 보여 준다
    line = out.splitlines()[-1]
    assert line.startswith("(지금은 적용 안 됨 - disabled_today) 미리보기(demo): ") and "골드 +" in line


def test_show_reports_reason_for_invalid_file(capsys):
    stance_path().parent.mkdir(parents=True, exist_ok=True)
    stance_path().write_text(json.dumps(sample_stance(version=2)), encoding="utf-8")
    out = _show(capsys)
    assert "상태: 형식 오류 (invalid)" in out and "사유: " in out and "version" in out
    assert "(지금은 적용 안 됨 - invalid) 미리보기(demo): 계획 기록 없음" in out


def test_show_stale_status(tmp_path, capsys, monkeypatch):
    _save(tmp_path)
    monkeypatch.setattr(cli, "_now", lambda: datetime(2026, 11, 9, 9, 30, tzinfo=SEOUL))
    out = _show(capsys)
    assert "상태: 오래됨 (stale)" in out and "사유: 평일 5일 넘게 갱신 없음" in out
    assert "작성: 2026-10-23 09:14" in out and "(지금은 적용 안 됨 - stale)" in out


# =============================================================================
# 계좌 선택 (--env)
# =============================================================================

def test_show_env_real_sets_profile_and_label(tmp_path, capsys):
    _save(tmp_path)
    out = _show(capsys, "--env", "real")
    assert os.environ["KIS_ENV"] == "real"
    assert "미리보기(real): 계획 기록 없음" in out


def test_show_default_env_is_current_profile(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("KIS_ENV", "real")
    _save(tmp_path)
    assert "미리보기(real): " in _show(capsys)
    assert os.environ["KIS_ENV"] == "real"


def test_show_env_picks_that_accounts_log_folder(tmp_path, capsys, monkeypatch):
    """LOG_DIR 이 없으면 logs/<env> - 계좌마다 자기 폴더의 계획을 쓴다 (프로젝트 루트는 임시 폴더로)."""
    monkeypatch.delenv("LOG_DIR")
    monkeypatch.setattr(logfiles, "PROJECT_ROOT", tmp_path)
    (tmp_path / "logs" / "real").mkdir(parents=True)
    (tmp_path / "logs" / "real" / "alloc-2026-10-22.jsonl").write_text(
        json.dumps(_plan_row()) + "\n", encoding="utf-8")
    _save(tmp_path)
    real_line = _show(capsys, "--env", "real").splitlines()[-1]
    assert real_line.startswith("미리보기(real): ") and "골드 +" in real_line
    assert "미리보기(demo): 계획 기록 없음" in _show(capsys, "--env", "demo")


def test_show_rejects_unknown_env(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["show", "--env", "paper"])
    assert exc.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_show_override_follows_env(tmp_path, capsys, monkeypatch):
    """'오늘 끄기' 상태 파일은 계좌별 - NEWS_OVERRIDE_PATH 가 없으면 config/news_override.<env>.json."""
    from strategy_builder.runtime import news_stance as store_mod

    monkeypatch.delenv("NEWS_OVERRIDE_PATH")
    monkeypatch.setattr(store_mod, "PROJECT_ROOT", tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "news_override.real.json").write_text(
        json.dumps({"day": "2026-10-23", "disabled": True}), encoding="utf-8")
    _save(tmp_path)
    assert "상태: 적용 중 (active)" in _show(capsys, "--env", "demo")
    assert "상태: 오늘 끔 (disabled_today)" in _show(capsys, "--env", "real")


# =============================================================================
# 계좌 설정 (뉴스 스탠스 켜짐·한도)
# =============================================================================

DEFAULT_LIMITS_TEXT = "기울기 ±10%p · 위성 종목당 5% · 합계 10%"


def _settings_file(env: str, data: Any, legacy: bool = False) -> Path:
    """임시 프로젝트의 계좌 설정 파일을 쓴다 (data 가 문자열이면 그대로). legacy 면 프로필 분리 전 공용 파일."""
    name = "bot_settings.json" if legacy else f"bot_settings.{env}.json"
    p = profile_mod.PROJECT_ROOT / "config" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return p


def _real_settings(**news: Any) -> Dict[str, Any]:
    """실전 규칙을 통과하는 초단타 값(상한 10만원·1회 9만원) 위에 뉴스 설정을 얹은 설정 파일 내용."""
    return {"max_order_amount": 100_000, "scalp_order_amount": 90_000, **news}


def _expected_preview(env: str, limits: NewsLimits) -> str:
    """기본 4종목 균등 계획에 샘플 스탠스를 이 한도로 적용한 미리보기 줄."""
    view = NewsStanceStore(now=lambda: FRI_MORNING).view(True)
    core, sats = adjust_weights(BASE_WEIGHTS, view.alloc, limits)
    return f"미리보기({env}): {describe_tilt(BASE_WEIGHTS, core, sats, BASE_NAMES)} (계획 2026-10-22 기준)"


def test_show_reads_limits_from_account_settings(tmp_path, capsys):
    _settings_file("demo", {"news_tilt_max_pct": 2, "news_sat_each_pct": 1, "news_sat_max_pct": 2})
    _save(tmp_path)
    _alloc_file("2026-10-22", [_plan_row()])
    out = _show(capsys)
    custom = _expected_preview("demo", NewsLimits(2.0, 1.0, 2.0))
    assert out.splitlines()[-1] == custom
    assert custom != _expected_preview("demo", NewsLimits())  # 기본 한도와 실제로 다른 결과
    assert "기본값" not in out  # 설정 파일을 읽었으니 대체 안내 없음


def test_show_limits_follow_env(tmp_path, capsys):
    _settings_file("demo", {"news_tilt_max_pct": 2, "news_sat_each_pct": 1, "news_sat_max_pct": 2})
    _settings_file("real", _real_settings(news_tilt_max_pct=4, news_sat_each_pct=2, news_sat_max_pct=3))
    _save(tmp_path)
    _alloc_file("2026-10-22", [_plan_row()])
    assert _show(capsys, "--env", "real").splitlines()[-1] == _expected_preview("real", NewsLimits(4.0, 2.0, 3.0))
    assert _show(capsys, "--env", "demo").splitlines()[-1] == _expected_preview("demo", NewsLimits(2.0, 1.0, 2.0))


def test_show_settings_off_reports_disabled_but_shows_content(tmp_path, capsys):
    _settings_file("demo", {"news_enabled": False})
    _save(tmp_path)
    _alloc_file("2026-10-22", [_plan_row()])
    out = _show(capsys)
    assert "상태: 설정 꺼짐 (disabled)" in out and "작성: 2026-10-23 09:14" in out
    assert out.splitlines()[-1].startswith("(지금은 적용 안 됨 - disabled) 미리보기(demo): ") and "기본값" not in out


def test_show_missing_settings_file_says_defaults_used(tmp_path, capsys):
    _save(tmp_path)
    _alloc_file("2026-10-22", [_plan_row()])
    lines = _show(capsys).splitlines()
    assert lines[-2] == f"한도: 계좌 설정 파일(bot_settings.demo.json)이 없어 기본값 사용 ({DEFAULT_LIMITS_TEXT})"
    assert lines[-1] == _expected_preview("demo", NewsLimits())  # 대체 안내는 미리보기 바로 앞, 미리보기가 마지막 줄
    assert sum("기본값" in x for x in lines) == 1  # 한 줄만


def test_show_unreadable_settings_file_says_defaults_used(tmp_path, capsys):
    path = _settings_file("demo", "{이건 JSON 이 아님")
    lines = _show(capsys).splitlines()
    note = next(x for x in lines if x.startswith("한도:"))
    assert note.startswith("한도: 계좌 설정 파일(bot_settings.demo.json)을 읽지 못해 기본값 사용 - JSONDecodeError: ")
    assert note.endswith(f"({DEFAULT_LIMITS_TEXT})") and sum("기본값" in x for x in lines) == 1
    assert path.exists()  # 읽기만 한다 (파일을 고치거나 지우지 않음)


@pytest.mark.parametrize("content, error_name", [
    ("[1, 2]", "SettingsError"),  # JSON 객체가 아님
    ({"news_tilt_max_pct": 99}, "SettingsError"),  # 범위 밖 - 봇도 이 파일은 거부한다
    ({"unknown_field": 1}, "SettingsError"),
])
def test_show_invalid_settings_file_says_defaults_used(tmp_path, capsys, content, error_name):
    _settings_file("demo", content)
    _save(tmp_path)
    _alloc_file("2026-10-22", [_plan_row()])
    lines = _show(capsys).splitlines()
    assert any(x.startswith(f"한도: 계좌 설정 파일(bot_settings.demo.json)을 읽지 못해 기본값 사용 - {error_name}: ")
               for x in lines)
    assert lines[-1] == _expected_preview("demo", NewsLimits())


def test_show_settings_path_that_cannot_be_read_says_defaults_used(capsys):
    (profile_mod.PROJECT_ROOT / "config" / "bot_settings.demo.json").mkdir(parents=True)  # 파일 자리에 폴더
    out = _show(capsys)
    assert "을 읽지 못해 기본값 사용 - " in out and "미리보기(demo): " in out.splitlines()[-1]


def test_show_demo_reads_legacy_shared_settings_file(tmp_path, capsys):
    """프로필 분리 전 공용 파일은 모의에서만 읽는다 (BotSettings.load 와 같은 규칙) - 실전은 못 찾은 것으로 본다."""
    _settings_file("demo", {"news_tilt_max_pct": 2, "news_sat_each_pct": 1, "news_sat_max_pct": 2}, legacy=True)
    _save(tmp_path)
    _alloc_file("2026-10-22", [_plan_row()])
    demo = _show(capsys, "--env", "demo")
    assert demo.splitlines()[-1] == _expected_preview("demo", NewsLimits(2.0, 1.0, 2.0)) and "기본값" not in demo
    real = _show(capsys, "--env", "real")
    assert "계좌 설정 파일(bot_settings.real.json)이 없어 기본값 사용" in real


def test_show_json_has_no_settings_note(tmp_path, capsys):
    _save(tmp_path)
    out = _show(capsys, "--json")
    assert json.loads(out)["version"] == 1 and "기본값" not in out  # 표준 출력은 JSON 그대로


def test_account_news_returns_enabled_limits_and_note():
    assert cli._account_news("demo") == (True, NewsLimits(), f"한도: 계좌 설정 파일(bot_settings.demo.json)이 없어 "
                                                              f"기본값 사용 ({DEFAULT_LIMITS_TEXT})")
    _settings_file("demo", {"news_enabled": False, "news_tilt_max_pct": 3.5, "news_sat_each_pct": 0, "news_sat_max_pct": 0})
    assert cli._account_news("demo") == (False, NewsLimits(3.5, 0.0, 0.0), "")


# =============================================================================
# when (지금 시각·분석 구간 시작·평가 대상 거래일)
# =============================================================================

def _kst(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0, micro: int = 0) -> datetime:
    """서울 시각 (시간대 포함)."""
    return datetime(year, month, day, hour, minute, second, micro, tzinfo=SEOUL)


def _when(capsys, monkeypatch, at: datetime, *args: str) -> Dict[str, str]:
    """시계를 at 으로 두고 `when` 을 실행해 (종료 0 확인) {키: 값} 으로 돌려준다 (`--json` 이면 JSON 객체)."""
    monkeypatch.setattr(cli, "_now", lambda: at)
    capsys.readouterr()
    assert cli.main(["when", *args]) == 0
    out = capsys.readouterr().out
    if "--json" in args:
        return json.loads(out)
    return dict(line.split("=", 1) for line in out.splitlines())


@pytest.mark.parametrize("at, start, assessed", [
    # 평일 15:30 전: 구간 = 전 평일 15:30 ~ 지금, 평가 대상 = 오늘
    (_kst(2026, 10, 23, 9, 30), "2026-10-22T15:30:00+09:00", "2026-10-23"),  # 금 아침 (가짜 시계 기본값)
    (_kst(2026, 10, 20, 9, 10), "2026-10-19T15:30:00+09:00", "2026-10-20"),  # 화 아침
    (_kst(2026, 10, 26, 9, 10), "2026-10-23T15:30:00+09:00", "2026-10-26"),  # 월 아침 → 지난 금 15:30
    (_kst(2026, 10, 26, 0, 0), "2026-10-23T15:30:00+09:00", "2026-10-26"),  # 월 자정
    # 평일 15:30 이후: 구간 = 오늘 15:30 ~ 지금, 평가 대상 = 다음 평일
    (_kst(2026, 10, 21, 16, 0), "2026-10-21T15:30:00+09:00", "2026-10-22"),  # 수 오후
    (_kst(2026, 10, 22, 21, 49), "2026-10-22T15:30:00+09:00", "2026-10-23"),  # 목 밤
    (_kst(2026, 10, 23, 17, 0), "2026-10-23T15:30:00+09:00", "2026-10-26"),  # 금 오후 → 다음 월
    # 주말: 구간 = 금 15:30 ~ 지금, 평가 대상 = 월
    (_kst(2026, 10, 24, 11, 0), "2026-10-23T15:30:00+09:00", "2026-10-26"),  # 토
    (_kst(2026, 10, 25, 20, 0), "2026-10-23T15:30:00+09:00", "2026-10-26"),  # 일
    # 15:30 경계: 정확히 15:30 이면 "엄격히 앞선" 15:30 은 전 평일 것, 평가 대상은 다음 평일
    (_kst(2026, 10, 27, 15, 30), "2026-10-26T15:30:00+09:00", "2026-10-28"),  # 화 15:30:00
    (_kst(2026, 10, 27, 15, 29, 59), "2026-10-26T15:30:00+09:00", "2026-10-27"),  # 화 15:29:59
    (_kst(2026, 10, 27, 15, 30, 1), "2026-10-27T15:30:00+09:00", "2026-10-28"),  # 화 15:30:01
    (_kst(2026, 10, 26, 15, 30), "2026-10-23T15:30:00+09:00", "2026-10-27"),  # 월 15:30:00 → 구간은 금 15:30 부터
    (_kst(2026, 10, 23, 15, 30), "2026-10-22T15:30:00+09:00", "2026-10-26"),  # 금 15:30:00
])
def test_when_cases(capsys, monkeypatch, at, start, assessed):
    out = _when(capsys, monkeypatch, at)
    assert out == {"now": at.isoformat(timespec="seconds"), "window_start": start, "assessed_day": assessed}


def test_when_text_is_three_key_value_lines(capsys, monkeypatch):
    monkeypatch.setattr(cli, "_now", lambda: _kst(2026, 10, 23, 9, 30))
    capsys.readouterr()
    assert cli.main(["when"]) == 0
    assert capsys.readouterr().out == (
        "now=2026-10-23T09:30:00+09:00\nwindow_start=2026-10-22T15:30:00+09:00\nassessed_day=2026-10-23\n")


def test_when_json_has_the_same_three_keys(capsys, monkeypatch):
    out = _when(capsys, monkeypatch, _kst(2026, 10, 24, 11, 0), "--json")
    assert list(out) == ["now", "window_start", "assessed_day"]
    assert out["assessed_day"] == "2026-10-26"


def test_when_json_is_one_line(capsys, monkeypatch):
    monkeypatch.setattr(cli, "_now", lambda: _kst(2026, 10, 23, 9, 30))
    capsys.readouterr()
    assert cli.main(["when", "--json"]) == 0
    out = capsys.readouterr().out
    assert out.count("\n") == 1 and out.endswith("}\n")


def test_when_drops_microseconds(capsys, monkeypatch):
    out = _when(capsys, monkeypatch, _kst(2026, 10, 23, 15, 29, 59, 999_999))
    assert out["now"] == "2026-10-23T15:29:59+09:00"
    assert out["assessed_day"] == "2026-10-23"  # 15:29:59.999 는 아직 15:30 전


def test_when_converts_other_timezones_to_seoul(capsys, monkeypatch):
    utc = datetime(2026, 10, 23, 0, 30, tzinfo=timezone.utc)  # = 서울 09:30
    assert _when(capsys, monkeypatch, utc) == _when(capsys, monkeypatch, _kst(2026, 10, 23, 9, 30))
    evening = datetime(2026, 10, 23, 8, 0, tzinfo=timezone.utc)  # = 서울 17:00 (같은 UTC 날짜지만 평가 대상은 다음 월)
    out = _when(capsys, monkeypatch, evening)
    assert out["now"] == "2026-10-23T17:00:00+09:00" and out["assessed_day"] == "2026-10-26"


def test_window_start_matches_brute_force_and_assessed_for():
    """3주 동안 15분 간격으로: 구간 시작 = 지금보다 앞선 평일 15:30 중 가장 늦은 것."""
    t = _kst(2026, 10, 12, 0, 0)
    end = _kst(2026, 11, 2, 0, 0)
    while t < end:
        candidates = [datetime.combine(t.date() - timedelta(days=i), news_mod.ASSESS_CUTOFF, tzinfo=SEOUL)
                      for i in range(10)]
        expected = max(c for c in candidates if c.weekday() < 5 and c < t)
        start = cli.window_start(t)
        assert start == expected, t
        assert start.weekday() < 5 and (start.hour, start.minute, start.second) == (15, 30, 0)
        t += timedelta(minutes=15)
    assert cli.window_start(_kst(2026, 10, 26, 9, 10)) == _kst(2026, 10, 23, 15, 30)


def test_when_assessed_day_is_news_assessed_for(capsys, monkeypatch):
    """2주 동안 한 시간 간격으로 `when` 의 평가 대상 거래일이 news.assessed_for 와 같다."""
    t = _kst(2026, 10, 19, 0, 0)
    for _ in range(14 * 24):
        out = _when(capsys, monkeypatch, t)
        assert out["assessed_day"] == news_mod.assessed_for(t).isoformat()
        t += timedelta(hours=1)


def test_when_rejects_unknown_option(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["when", "--env", "demo"])
    assert exc.value.code == 2


# =============================================================================
# 입출력·진입점
# =============================================================================

def test_real_clock_is_seoul_aware():
    t = REAL_NOW()
    assert t.tzinfo is not None and t.utcoffset().total_seconds() == 9 * 3600
    assert abs((t - datetime.now(SEOUL)).total_seconds()) < 5


def test_main_requires_subcommand(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main([])
    assert exc.value.code == 2


def test_main_reads_dotenv_before_resolving_paths(monkeypatch, capsys):
    """봇이 .env 의 경로(LOG_DIR·NEWS_STANCE_PATH …)를 쓰므로 스크립트도 같은 .env 를 읽는다 (없는 값만 채운다)."""
    import dotenv

    seen = []
    monkeypatch.setattr(dotenv, "load_dotenv", lambda path=None, *a, **k: seen.append(Path(path)) or True)
    _show(capsys)
    assert seen == [ROOT / ".env"]


def test_output_is_utf8_even_if_stream_encoding_is_not(tmp_path, monkeypatch):
    """콘솔·파이프 인코딩이 한글을 못 담아도(PYTHONIOENCODING 없이) 출력은 UTF-8 로 나간다."""
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="ascii", errors="strict", write_through=True)
    monkeypatch.setattr(sys, "stdout", stream)
    assert cli.main(["show"]) == 0
    assert "상태: 없음" in raw.getvalue().decode("utf-8")


def test_output_works_with_streams_that_cannot_reconfigure(monkeypatch):
    out, err = io.StringIO(), io.StringIO()  # reconfigure 가 없는 스트림
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    assert cli.main(["write", str(ROOT / "no-such-draft.json")]) == 2
    assert err.getvalue().startswith("거부: ")
    assert out.getvalue() == ""


def test_script_runs_as_a_program_with_korean_output(tmp_path):
    """python scripts/news_stance.py 로 실행 - 프로젝트 import 경로와 한글 출력 (PYTHONIOENCODING·PYTHONUTF8 없이)."""
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8")}
    env.update(NEWS_STANCE_PATH=str(tmp_path / "stance.json"), NEWS_OVERRIDE_PATH=str(tmp_path / "override.json"),
               LOG_DIR=str(tmp_path / "logs"), KIS_ENV="demo")
    done = subprocess.run([sys.executable, str(ROOT / "scripts" / "news_stance.py"), "show"],
                          capture_output=True, env=env, cwd=tmp_path, timeout=60)
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    assert "상태: 없음 (none)" in done.stdout.decode("utf-8")
    bad = subprocess.run([sys.executable, str(ROOT / "scripts" / "news_stance.py"), "write", str(tmp_path / "x.json")],
                         capture_output=True, env=env, cwd=tmp_path, timeout=60)
    assert bad.returncode == 2 and bad.stderr.decode("utf-8").startswith("거부: 초안 파일을 찾을 수 없음")


def test_when_runs_as_a_program_with_the_real_clock(tmp_path):
    """python scripts/news_stance.py when [--json] - 허용 목록(`Bash(python scripts/news_stance.py:*)`)이 덮는 명령으로 서울 시각이 나온다."""
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8")}
    env.update(NEWS_STANCE_PATH=str(tmp_path / "stance.json"), LOG_DIR=str(tmp_path / "logs"), KIS_ENV="demo")
    script = str(ROOT / "scripts" / "news_stance.py")
    text = subprocess.run([sys.executable, script, "when"], capture_output=True, env=env, cwd=tmp_path, timeout=60)
    assert text.returncode == 0, text.stderr.decode("utf-8", "replace")
    lines = text.stdout.decode("utf-8").splitlines()
    assert [x.split("=", 1)[0] for x in lines] == ["now", "window_start", "assessed_day"]
    as_json = subprocess.run([sys.executable, script, "when", "--json"], capture_output=True, env=env, cwd=tmp_path,
                             timeout=60)
    data = json.loads(as_json.stdout.decode("utf-8"))
    assert list(data) == ["now", "window_start", "assessed_day"]
    now = datetime.fromisoformat(data["now"])
    assert now.utcoffset() == timedelta(hours=9) and abs((now - datetime.now(SEOUL)).total_seconds()) < 60
    assert datetime.fromisoformat(data["window_start"]) < now
    assert data["assessed_day"] == news_mod.assessed_for(now).isoformat()
