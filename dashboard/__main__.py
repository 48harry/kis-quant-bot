"""
대시보드 실행 (계좌별 별도 프로세스)

    python -m dashboard --env demo     # 모의투자  http://127.0.0.1:8100
    python -m dashboard --env real     # 실전투자  http://127.0.0.1:8101

kis_auth 는 프로세스당 계좌 하나만 다루므로 모의·실전은 각각 따로 띄운다.
설정(config/bot_settings.<env>.json)·로그(logs/<env>/)·토큰(config/KIS날짜-<svr>)이 계좌별로 분리된다.
"""

import argparse
import logging
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)  # logs/, config/ 상대경로 기준
sys.path.insert(0, str(ROOT))


def main() -> None:
    """CLI 진입점: 계좌(--env)·포트(--port)를 정하고 uvicorn 으로 dashboard.app 을 띄운다.

    순서가 중요하다: KIS_ENV 는 main/kis_auth 를 import 하기 전에 정해야 한다(프로세스당 계좌 하나).
    - config/kis_devlp.yaml(또는 KIS_CONFIG_DIR) 이 없으면 안내 문구와 함께 종료한다.
    - --port 는 DASHBOARD_PORT_<ENV> 환경변수로 넘긴다 (기본 demo 8100 / real 8101).
    - DASHBOARD_HOST 가 루프백이 아닌데 DASHBOARD_TOKEN 이 없으면 기동을 거부한다.
    - logging.basicConfig 는 여기(실행 진입점)에서만 부른다. 콘솔은 run_dashboard.bat 이 dashboard.log 에 계속
      쌓으므로 경고 이상만(CONSOLE_LOG_LEVEL, 기본 WARNING) 내보내고 uvicorn 접근 로그(2초 폴링마다 한 줄)는 끈다.
      전체 로그는 logs/<env>/bot·errors-날짜.jsonl 과 화면 로그 버퍼가 루트 레벨 INFO 로 받는다.
    """
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    ap = argparse.ArgumentParser(description="자동매매 대시보드")
    ap.add_argument("--env", choices=["demo", "real"], help="계좌 (기본: .env 의 KIS_ENV 또는 demo)")
    ap.add_argument("--port", type=int, help="포트 (기본: demo 8100 / real 8101)")
    args = ap.parse_args()

    if args.env:
        os.environ["KIS_ENV"] = args.env  # main/kis_auth import 전에 정해야 한다
    cfg = Path(os.environ.get("KIS_CONFIG_DIR") or ROOT / "config") / "kis_devlp.yaml"
    if not cfg.is_file():  # kis_auth 가 import 시점에 읽으므로 없으면 긴 트레이스백으로 죽는다
        sys.exit(f"KIS 설정 파일이 없습니다: {cfg}\n"
                 "config/kis_devlp.example.yaml 을 복사해 앱키·계좌를 채우세요 (docs/USER_GUIDE.md 3-1)")
    from strategy_builder.runtime import profile

    env = profile.current()
    os.environ["KIS_ENV"] = env
    if args.port:
        os.environ[f"DASHBOARD_PORT_{env.upper()}"] = str(args.port)
    port = profile.port(env)
    host = os.environ.get("DASHBOARD_HOST", "127.0.0.1")
    if host not in ("127.0.0.1", "localhost") and not os.environ.get("DASHBOARD_TOKEN"):
        sys.exit("외부 바인드(DASHBOARD_HOST) 시 DASHBOARD_TOKEN 설정이 필수입니다")

    from strategy_builder.envutil import env_str

    console = logging.StreamHandler()
    level = env_str("CONSOLE_LOG_LEVEL", "WARNING").upper()
    console.setLevel(level if level in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL") else "WARNING")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
                        handlers=[console])
    print(f"{profile.LABELS[env]} 대시보드: http://{host}:{port}")
    import uvicorn

    uvicorn.run("dashboard.app:app", host=host, port=port, log_level="info", access_log=False)


if __name__ == "__main__":
    main()
