"""
연구·감사 데이터 백업 (로컬 파일만 - KIS 호출 없음)

    python scripts/backup_data.py --dest D:\\backup              # → D:\\backup\\quant-data-YYYYMMDD-HHMMSS.zip
    python scripts/backup_data.py --dest "%USERPROFILE%\\OneDrive\\quant-backup"

담는 것: logs/<env>/ 의 ticks·shadow·events·fills 기록(압축본 포함)과 reports/, logs/real/bars(1분봉),
logs/daily(일봉), config/bot_settings·bot_positions(운영 설정·봇 포지션 - 비밀값 없음).
빼는 것: config/kis_devlp.yaml(앱키·계좌), 토큰 캐시(config/KIS…), .env, 운영 로그(bot·errors·dashboard.log -
양이 많고 30일 뒤 지워지는 진단용). 이 PC 한 곳에만 있는 데이터를 잃지 않으려는 것이라 대상 폴더는
프로젝트 밖(다른 디스크·클라우드 동기화 폴더)이어야 한다.
"""

from __future__ import annotations

import argparse
import re
import sys
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Iterator, List, Optional

ROOT = Path(__file__).resolve().parents[1]

# logs/<env>/ 안에서 담을 날짜별 기록 (운영 로그 bot·errors 는 제외)
_DATA_FILE = re.compile(r"^(ticks|shadow|events|fills)-\d{4}-\d{2}-\d{2}\.jsonl(\.gz)?$")
_CONFIG_FILE = re.compile(r"^bot_(settings|positions)(\.[a-z]+)?\.json$")


def backup_files(root: Path) -> Iterator[Path]:
    """백업할 파일 (root 기준 경로). 비밀값·토큰·운영 로그는 이름 규칙으로 처음부터 고르지 않는다.

    Args:
        root: 프로젝트 폴더.

    Yields:
        담을 파일의 절대 경로.
    """
    logs = root / "logs"
    if logs.is_dir():
        # logs/ 바로 아래: 계좌별 폴더(logs/<env>)를 나누기 전(2026-09-28) 기록
        yield from sorted(f for f in logs.iterdir() if f.is_file() and _DATA_FILE.match(f.name))
        for env_dir in sorted(p for p in logs.iterdir() if p.is_dir() and p.name not in ("daily",)):
            for f in sorted(env_dir.iterdir()):
                if f.is_file() and _DATA_FILE.match(f.name):
                    yield f
            for sub, pattern in (("reports", "*.md"), ("bars", "*.csv")):
                yield from sorted(p for p in (env_dir / sub).glob(pattern) if p.is_file())
        yield from sorted(p for p in (logs / "daily").glob("*.csv") if p.is_file())
    config = root / "config"
    if config.is_dir():
        yield from sorted(p for p in config.iterdir() if p.is_file() and _CONFIG_FILE.match(p.name))


def main(argv: Optional[List[str]] = None) -> Path:
    """CLI: 백업 zip 을 만들고 경로를 출력·반환한다.

    Args:
        argv: 명령행 인자 (None 이면 sys.argv).

    Returns:
        만든 zip 파일 경로.

    Raises:
        SystemExit: 대상 폴더가 프로젝트 안이거나 담을 파일이 없을 때.
    """
    ap = argparse.ArgumentParser(description="연구·감사 데이터(틱·섀도·이벤트·분봉·일봉·설정) 백업 zip")
    ap.add_argument("--dest", required=True, help="백업 폴더 (프로젝트 밖 - 다른 디스크·클라우드 동기화 폴더)")
    ap.add_argument("--root", default=str(ROOT), help="프로젝트 폴더 (기본: 이 스크립트의 상위)")
    args = ap.parse_args(argv)

    root, dest = Path(args.root).resolve(), Path(args.dest).expanduser().resolve()
    if dest == root or root in dest.parents:
        sys.exit(f"백업 폴더는 프로젝트 폴더 밖이어야 합니다: {dest}")
    files = list(backup_files(root))
    if not files:
        sys.exit(f"백업할 파일이 없습니다: {root}")
    dest.mkdir(parents=True, exist_ok=True)
    out = dest / f"quant-data-{datetime.now():%Y%m%d-%H%M%S}.zip"
    tmp = out.with_suffix(".zip.tmp")
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for f in files:
            # 이미 압축된 .gz 는 다시 압축하지 않는다 (시간만 든다)
            z.write(f, f.relative_to(root).as_posix(),
                    compress_type=zipfile.ZIP_STORED if f.suffix == ".gz" else zipfile.ZIP_DEFLATED)
    tmp.replace(out)  # 다 쓴 뒤에만 이름을 붙인다 (중간에 끊긴 zip 을 백업으로 믿지 않게)
    size_mb = out.stat().st_size / 1e6
    print(f"백업 완료: {out} ({len(files)}개 파일, {size_mb:.1f}MB)")
    return out


if __name__ == "__main__":
    main()
