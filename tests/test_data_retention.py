"""
로그 보관 정책 (2026-10-18): 연구·감사 데이터(틱·섀도·이벤트)는 지우지 않고 오래된 틱은 gzip 으로 줄이며,
운영 로그(bot·errors)만 LOG_RETENTION_DAYS 로 지운다. 재생·연구 스크립트는 압축된 틱도 읽는다.
"""

import gzip
import json
import logging
import zipfile
from datetime import date, datetime

import pytest

from strategy_builder.runtime import BOT_STATE, logfiles
from strategy_builder.runtime.logfiles import (
    DailyJsonlWriter,
    compress_old_files,
    open_text,
    setup_file_logging,
    teardown_file_logging,
)

ROWS = '{"code": "069500", "price": 1}\n{"code": "069500", "price": 2}\n'


def test_keep_days_zero_never_deletes_old_files(tmp_path):
    old = tmp_path / "ticks-2025-01-01.jsonl"
    old.write_text(ROWS, encoding="utf-8")
    w = DailyJsonlWriter(tmp_path, "ticks", keep_days=0, today=lambda: date(2026, 11, 1))
    w.write_line('{"a": 1}')
    w.close()
    assert old.read_text(encoding="utf-8") == ROWS


def test_data_retention_defaults_to_keep_forever(monkeypatch):
    monkeypatch.delenv("DATA_RETENTION_DAYS", raising=False)
    assert logfiles.data_retention_days() == 0
    monkeypatch.setenv("DATA_RETENTION_DAYS", "400")
    assert logfiles.data_retention_days() == 400
    monkeypatch.setenv("DATA_RETENTION_DAYS", "abc")  # 잘못된 값은 경고 후 기본값(보관)
    assert logfiles.data_retention_days() == 0


def test_file_logging_deletes_old_logs_but_keeps_old_events(tmp_path):
    d = tmp_path / "logs"
    d.mkdir()
    for name in ("bot-2025-01-01.jsonl", "errors-2025-01-01.jsonl", "events-2025-01-01.jsonl"):
        (d / name).write_text("{}\n", encoding="utf-8")
    setup_file_logging(d, keep_days=30)
    try:
        logging.getLogger("main").warning("파일을 연다")  # bot·errors 파일 → 보관 기간 정리
        BOT_STATE.add_event("system", "세션 시작")  # events 파일 → 지우지 않음
    finally:
        teardown_file_logging()
    assert not (d / "bot-2025-01-01.jsonl").exists()
    assert not (d / "errors-2025-01-01.jsonl").exists()
    assert (d / "events-2025-01-01.jsonl").exists()


def test_compress_old_files_gzips_only_old_files_of_prefix(tmp_path):
    old, recent, other = (tmp_path / "ticks-2026-10-01.jsonl", tmp_path / "ticks-2026-10-15.jsonl",
                          tmp_path / "shadow-2026-10-01.jsonl")
    for p in (old, recent, other):
        p.write_text(ROWS, encoding="utf-8")
    (tmp_path / "ticks-2026-09-01.jsonl").mkdir()  # 이름만 같은 폴더 - 건너뛰고 예외 없이 계속
    (tmp_path / "ticks-2026-13-45.jsonl").write_text(ROWS, encoding="utf-8")  # 날짜가 아닌 이름 - 그대로 둔다

    assert compress_old_files(tmp_path, "ticks", older_than_days=7, today=date(2026, 10, 20)) == 1

    gz = tmp_path / "ticks-2026-10-01.jsonl.gz"
    assert not old.exists()
    with gzip.open(gz, "rt", encoding="utf-8") as f:
        assert f.read() == ROWS
    assert recent.read_text(encoding="utf-8") == ROWS and other.read_text(encoding="utf-8") == ROWS
    assert (tmp_path / "ticks-2026-13-45.jsonl").exists()


def test_jsonl_files_lists_both_forms_by_date_and_prefers_plain(tmp_path):
    for name in ("ticks-2026-10-02.jsonl.gz", "ticks-2026-10-01.jsonl", "ticks-2026-10-03.jsonl",
                 "ticks-2026-10-03.jsonl.gz", "ticks-2026-10-04.jsonl.bak", "shadow-2026-10-01.jsonl"):
        (tmp_path / name).write_text("", encoding="utf-8")
    # 같은 날짜가 둘 다 있으면(압축 뒤 원본 삭제 실패) 원본 하나만 - 같은 틱을 두 번 읽지 않게
    assert [p.name for p in logfiles.jsonl_files(tmp_path, "ticks")] == [
        "ticks-2026-10-01.jsonl", "ticks-2026-10-02.jsonl.gz", "ticks-2026-10-03.jsonl"]


def test_compress_skips_today_and_keeps_plain_file_when_gzip_fails(tmp_path, monkeypatch):
    plain = tmp_path / "ticks-2026-10-01.jsonl"
    plain.write_text(ROWS, encoding="utf-8")

    def broken_open(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(logfiles.gzip, "open", broken_open)
    assert compress_old_files(tmp_path, "ticks", older_than_days=7, today=date(2026, 10, 20)) == 0
    assert plain.read_text(encoding="utf-8") == ROWS  # 압축 실패면 원본을 지우지 않는다
    assert not (tmp_path / "ticks-2026-10-01.jsonl.gz").exists()  # 쓰다 만 압축 파일도 남기지 않는다


def test_open_text_reads_gzip_and_falls_back_to_compressed_name(tmp_path):
    gz = tmp_path / "ticks-2026-10-01.jsonl.gz"
    with gzip.open(gz, "wt", encoding="utf-8") as f:
        f.write(ROWS)
    with open_text(gz) as f:
        assert f.read() == ROWS
    with open_text(tmp_path / "ticks-2026-10-01.jsonl") as f:  # 압축된 뒤 예전 이름으로 불러도
        assert f.read() == ROWS
    plain = tmp_path / "ticks-2026-10-02.jsonl"
    plain.write_text(ROWS, encoding="utf-8")
    with open_text(plain) as f:
        assert f.read() == ROWS


def test_scalp_backtest_reads_compressed_tick_file(tmp_path):
    import scripts.scalp_backtest as sb

    row = {"ts": "2026-10-01T10:00:00", "code": "069500", "price": 100, "bid1": 99, "ask1": 101,
           "bid_vol": 1, "ask_vol": 2}
    with gzip.open(tmp_path / "ticks-2026-10-01.jsonl.gz", "wt", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")
    got = list(sb.ticks_from_jsonl(str(tmp_path / "ticks-2026-10-01.jsonl"), "069500"))
    assert got == [(datetime(2026, 10, 1, 10).timestamp(), 100.0, 1, 2, 99, 101)]


def test_research_horizon_spreads_include_compressed_ticks(tmp_path):
    import scripts.research_horizon as rh

    with gzip.open(tmp_path / "ticks-2026-10-01.jsonl.gz", "wt", encoding="utf-8") as f:
        f.write(json.dumps({"code": "069500", "bid1": 99, "ask1": 101}) + "\n")
    (tmp_path / "ticks-2026-10-02.jsonl").write_text(json.dumps({"code": "069500", "bid1": 99, "ask1": 101}) + "\n",
                                                     encoding="utf-8")
    assert rh.spreads_from_ticks(str(tmp_path)) == {"069500": pytest.approx(2.0)}


# ---------------------------------------------------------------------------
# 데이터 백업 (scripts/backup_data.py) - 비밀값은 절대 넣지 않는다
# ---------------------------------------------------------------------------

def _fake_project(root):
    """백업 대상·제외 대상이 섞인 가짜 프로젝트 폴더."""
    files = {
        "logs/real/ticks-2026-10-01.jsonl.gz": b"gz",
        "logs/real/ticks-2026-10-02.jsonl": b"t",
        "logs/real/shadow-2026-10-02.jsonl": b"s",
        "logs/real/events-2026-10-02.jsonl": b"e",
        "logs/real/fills-2026-10-02.jsonl": b"f",
        "logs/real/reports/report-2026-10-02.md": b"r",
        "logs/real/bars/069500-20261002.csv": b"b",
        "logs/daily/069500.csv": b"d",
        "logs/demo/events-2026-10-02.jsonl": b"de",
        "config/bot_settings.real.json": b"{}",
        "config/bot_positions.real.json": b"{}",
        # 아래는 제외 (비밀값·토큰·운영 로그)
        "config/kis_devlp.yaml": b"my_app: SECRET",
        "config/KIS20261002-prod": b"token: SECRET",
        ".env": b"APP_SECRET=SECRET",
        "logs/real/bot-2026-10-02.jsonl": b"x",
        "logs/real/errors-2026-10-02.jsonl": b"x",
        "logs/real/dashboard.log": b"x",
    }
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


def test_backup_data_zips_research_data_without_secrets(tmp_path):
    import scripts.backup_data as bd

    root, dest = tmp_path / "proj", tmp_path / "backup"
    _fake_project(root)
    out = bd.main(["--root", str(root), "--dest", str(dest)])

    with zipfile.ZipFile(out) as z:
        names = set(z.namelist())
        assert z.read("logs/real/ticks-2026-10-02.jsonl") == b"t"
    assert names == {
        "logs/real/ticks-2026-10-01.jsonl.gz", "logs/real/ticks-2026-10-02.jsonl", "logs/real/shadow-2026-10-02.jsonl",
        "logs/real/events-2026-10-02.jsonl", "logs/real/fills-2026-10-02.jsonl", "logs/real/reports/report-2026-10-02.md",
        "logs/real/bars/069500-20261002.csv", "logs/daily/069500.csv", "logs/demo/events-2026-10-02.jsonl",
        "config/bot_settings.real.json", "config/bot_positions.real.json",
    }
    assert out.parent == dest and out.name.startswith("quant-data-") and out.suffix == ".zip"


def test_backup_data_with_nothing_to_back_up_exits(tmp_path):
    import scripts.backup_data as bd

    (tmp_path / "proj").mkdir()  # logs/·config/ 가 아직 없는 새 설치
    with pytest.raises(SystemExit, match="백업할 파일이 없습니다"):
        bd.main(["--root", str(tmp_path / "proj"), "--dest", str(tmp_path / "backup")])
    assert not (tmp_path / "backup").exists()


def test_backup_data_refuses_destination_inside_project(tmp_path):
    import scripts.backup_data as bd

    root = tmp_path / "proj"
    _fake_project(root)
    with pytest.raises(SystemExit, match="프로젝트 폴더 밖"):
        bd.main(["--root", str(root), "--dest", str(root / "logs" / "backup")])
