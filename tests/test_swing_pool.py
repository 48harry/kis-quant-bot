"""scripts/swing_pool.py - 스윙 연구 업종 ETF 후보 풀·선택 (네트워크·KIS 없음)."""

import io
import zipfile
from pathlib import Path
from typing import List, Sequence, Tuple

import pandas as pd
import pytest

import scripts.swing_pool as sp


def _line(code: str, name: str, group: str) -> bytes:
    """마스터 한 줄 (part1 = 단축코드 9 + 표준코드 12 + 한글명, part2 = 그룹코드 + 공백)."""
    part1 = code.encode().ljust(9) + b"KR7" + code.encode() + b"000" + name.encode("cp949")
    return part1 + group.encode() + b" " * (sp.PART2_LEN - 2)


def _daily(folder: Path, code: str, rows: Sequence[Tuple[str, float, int]]) -> None:
    """일봉 CSV (date, close, volume 만 의미 있음)."""
    df = pd.DataFrame([{"date": d, "open": c, "high": c, "low": c, "close": c, "volume": v} for d, c, v in rows])
    df.to_csv(folder / f"{code}.csv", index=False)


def test_parse_master_reads_code_name_group() -> None:
    """앞 9바이트 끝 6자리 = 코드, 21바이트부터 = 이름, 마지막 228바이트의 앞 2자 = 그룹."""
    df = sp.parse_master(b"\n".join([_line("069500", "KODEX 200", "EF"), _line("005930", "삼성전자", "ST")]))
    assert df.to_dict("records") == [{"code": "069500", "name": "KODEX 200", "group": "EF"},
                                     {"code": "005930", "name": "삼성전자", "group": "ST"}]


def test_parse_master_skips_short_and_bad_lines() -> None:
    """part2 보다 짧은 줄·숫자가 아닌 코드는 건너뛴다."""
    df = sp.parse_master(b"\n".join([b"short", _line("A12345", "X", "EF"), _line("091160", "KODEX 반도체", "EF")]))
    assert df["code"].tolist() == ["091160"]


def test_classify_reasons() -> None:
    """첫 해당 사유: 코드 사전 거름 → 제외 이름 → 인버스·선물 → 시장 전체. ST 행은 빠진다."""
    m = pd.DataFrame([("091160", "KODEX 반도체", "EF"), ("069500", "KODEX 200", "EF"),
                      ("114800", "KODEX 인버스", "EF"), ("122630", "KODEX 레버리지", "EF"),
                      ("139260", "TIGER 200 IT", "EF"), ("152100", "ARIRANG 200", "EF"),
                      ("005930", "삼성전자", "ST")], columns=["code", "name", "group"])
    r = sp.classify(m).set_index("code")["reason"].to_dict()
    assert r == {"091160": "", "069500": "broad_market", "114800": "inverse_or_futures",
                 "122630": "excluded_name", "139260": "", "152100": "code_prefilter"}


def test_classify_futures_name() -> None:
    """이름에 '선물'이 있으면 인버스·선물로 뺀다."""
    m = pd.DataFrame([("130680", "TIGER 원유선물Enhanced", "EF")], columns=["code", "name", "group"])
    assert sp.classify(m)["reason"].tolist() == ["inverse_or_futures"]


def test_listing_check(tmp_path: Path) -> None:
    """상장일 ≤ 2011-06-30 이고 마지막 날 ≥ 2026-10-16 이어야 풀."""
    _daily(tmp_path, "000001", [("20110630", 100, 1), ("20261016", 100, 1)])
    _daily(tmp_path, "000002", [("20110701", 100, 1), ("20261016", 100, 1)])
    _daily(tmp_path, "000003", [("20100104", 100, 1), ("20261015", 100, 1)])
    df = sp.listing_check(tmp_path, ["000001", "000002", "000003", "000004"]).set_index("code")
    assert df["reason"].to_dict() == {"000001": "", "000002": "listed_after", "000003": "not_listed_on",
                                      "000004": "no_daily"}
    assert df.loc["000001", "first"] == "2011-06-30" and df.loc["000001", "last"] == "2026-10-16"
    assert df.loc["000001", "rows"] == 2 and df.loc["000004", "rows"] == 0


def test_select_top_uses_2020_value_only(tmp_path: Path) -> None:
    """2020 평균 거래대금 상위 6개, 동률은 코드 오름차순. 2019·2021 행은 순위에 안 든다."""
    vols = {"000001": 10, "000002": 70, "000003": 30, "000004": 30, "000005": 50, "000006": 60, "000007": 5}
    for code, v in vols.items():
        big = 10_000 if code == "000007" else 1
        _daily(tmp_path, code, [("20191230", 100, v * big), ("20200102", 100, v), ("20201230", 100, v),
                                ("20210104", 100, v * big)])
    df = sp.select_top(tmp_path, list(vols))
    assert df["code"].tolist() == ["000002", "000006", "000005", "000003", "000004", "000001"]
    assert df["rank"].tolist() == [1, 2, 3, 4, 5, 6]
    assert df.loc[df["code"] == "000002", "avg_value"].item() == pytest.approx(7000.0)


def test_select_top_fewer_than_n(tmp_path: Path) -> None:
    """2020 자료가 있는 종목이 n 개보다 적으면 있는 것만."""
    _daily(tmp_path, "000001", [("20200102", 100, 1)])
    _daily(tmp_path, "000002", [("20210104", 100, 1)])
    assert sp.select_top(tmp_path, ["000001", "000002", "000003"])["code"].tolist() == ["000001"]


class _Resp:
    """urlopen 가짜 응답."""

    def __init__(self, data: bytes) -> None:
        """응답 본문."""
        self.data = data

    def read(self) -> bytes:
        """본문."""
        return self.data

    def __enter__(self) -> "_Resp":
        """with 진입."""
        return self

    def __exit__(self, *args: object) -> None:
        """with 끝."""


def _zip(lines: List[bytes]) -> bytes:
    """마스터 zip (mst 하나)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("kospi_code.mst", b"\n".join(lines))
    return buf.getvalue()


GOOD = [_line("069500", "KODEX 200", "EF"), _line("114800", "KODEX 인버스", "EF"), _line("005930", "삼성전자", "ST"),
        _line("091160", "KODEX 반도체", "EF")]


def test_main_master_saves_csv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    """내려받은 마스터를 CSV 로 저장하고 종목 수를 알린다."""
    monkeypatch.setattr(sp.urllib.request, "urlopen", lambda url, timeout: _Resp(_zip(GOOD)))
    out = tmp_path / "master.csv"
    assert sp.main(["master", "--out", str(out)]) == 0
    saved = pd.read_csv(out, dtype=str)
    assert saved["code"].tolist() == ["069500", "114800", "005930", "091160"]
    assert "4" in capsys.readouterr().out


def test_main_master_rejects_wrong_group_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                capsys: pytest.CaptureFixture) -> None:
    """069500·114800 이 EF, 005930 이 ST 가 아니면 저장하지 않고 2."""
    bad = [_line("069500", "KODEX 200", "ST"), _line("114800", "KODEX 인버스", "EF"), _line("005930", "삼성전자", "ST")]
    monkeypatch.setattr(sp.urllib.request, "urlopen", lambda url, timeout: _Resp(_zip(bad)))
    out = tmp_path / "master.csv"
    assert sp.main(["master", "--out", str(out)]) == 2
    assert not out.exists()
    assert "그룹 코드 확인 실패" in capsys.readouterr().out


def test_main_pool_and_select(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    """pool 은 사유를 매긴 표를 쓰고, select 는 풀(사유 '')에서 상위를 고른다. 화면에 가격 열 이름은 없다."""
    master = tmp_path / "master.csv"
    pd.DataFrame([("091160", "KODEX 반도체", "EF"), ("091170", "KODEX 은행", "EF"), ("069500", "KODEX 200", "EF"),
                  ("005930", "삼성전자", "ST")], columns=["code", "name", "group"]).to_csv(master, index=False)
    daily = tmp_path / "daily"
    daily.mkdir()
    _daily(daily, "091160", [("20100104", 100, 5), ("20200102", 100, 5), ("20261016", 100, 5)])
    pool = tmp_path / "pool.csv"
    assert sp.main(["pool", "--master", str(master), "--daily", str(daily), "--out", str(pool)]) == 0
    table = pd.read_csv(pool, dtype=str, keep_default_na=False).set_index("code")
    assert table["reason"].to_dict() == {"091160": "", "091170": "no_daily", "069500": "broad_market"}
    sel = tmp_path / "select.csv"
    assert sp.main(["select", "--pool", str(pool), "--daily", str(daily), "--out", str(sel)]) == 0
    assert pd.read_csv(sel, dtype={"code": str})["code"].tolist() == ["091160"]
    out = capsys.readouterr().out
    assert "091170" in out  # 받을 종목 안내
    for word in ("close", "open", "high", "low"):
        assert word not in out


def test_main_pool_without_missing_daily(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    """풀 종목의 일봉이 모두 있으면 받을 종목 안내가 없다."""
    master = tmp_path / "master.csv"
    pd.DataFrame([("091160", "KODEX 반도체", "EF")], columns=["code", "name", "group"]).to_csv(master, index=False)
    _daily(tmp_path, "091160", [("20100104", 100, 5), ("20261016", 100, 5)])
    assert sp.main(["pool", "--master", str(master), "--daily", str(tmp_path), "--out", str(tmp_path / "p.csv")]) == 0
    assert "받아야 할" not in capsys.readouterr().out
