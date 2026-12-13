# CLAUDE.md

## Project Memory
- 구조·모듈 의존성·데이터 흐름은 `docs/Architecture.md`. 모듈을 추가·이동하거나 흐름이 바뀌면 함께 고친다.
- 설계 결정은 `docs/superpowers/specs/` 스펙에 남긴다. 코드 주석의 `research-log §…`·`MEMORY §…` 는 공개하지 않는 개인 운영·연구 기록을 가리킨다.
- 사용자에게 보이는 동작(설정 항목·기본값·화면·운영 절차)이 바뀌면 `docs/USER_GUIDE.md` 도 함께 고친다.

## Repository Layout
| 경로 | 내용 | 비고 |
|---|---|---|
| `main.py`, `kis_auth.py`, `strategy_builder/core/` | 봇 오케스트레이션(`SignalClient`·`KillSwitch`·세션 루프), KIS 인증·REST 관문, 조회·주문·잔고·호가 폴링·호가 단위 | 주 작업 대상 |
| `strategy_builder/strategies/allocation.py`, `runtime/alloc_runner.py`, `alloc_state.py`, `alloc_report.py` | 자산배분(`STRATEGY=alloc`): 순수 로직(신호·비중·정수 주식·재조정 주문, 연구 스크립트와 공유) + 하루 실행기(15:10 재조정·낙폭 한도) + 상태 파일·보고서 절 | 기록 `logs/<env>/alloc-날짜.jsonl`, 상태 `config/alloc_state.<env>.json`, 스펙 `docs/superpowers/specs/2026-10-21-alloc-strategy-design.md` |
| `strategy_builder/strategies/scalper.py`, `market_stance.py`, `shadow.py`, `scripts/scalp_backtest.py` | 초단타 엔진(옵션 전략, 순수 로직) + 시장 스탠스(기준 종목 전일 대비 4등급, 엔진이 적용) + 섀도(가상) 매매 + 틱 재생 백테스트(`--all-codes` 여러 종목 동시) | **동결**(2026-11-14 마지막 시험 미통과 - research-log §2-31, MEMORY §3-5): 엔진 진입·청산·파라미터·프리셋 변경 금지, 공유 코드 안전성 버그만. 틱 `logs/<env>/ticks-날짜.jsonl`, 가상 청산 `shadow-날짜.jsonl` |
| `strategy_builder/runtime/overnight.py`, `overnight_report.py`, `scripts/research_overnight.py` | 오버나잇 다리(`strategy=scalp` 세션 안, 기본 꺼짐): 아침 매도·15:12 매수·120일선 필터·낙폭 정지 + 보고서 절 + 사전 등록 평가 | 상태 `config/overnight_state.<env>.json`, 기록 `logs/<env>/overnight-날짜.jsonl`, 스펙 `docs/superpowers/specs/2026-10-30-overnight-design.md`, 계약 MEMORY §3-10 |
| `scripts/research_intraday.py` | 초단타 마지막 시험(사전 등록 판정, 완료 - 2026-11-14 `VERDICT: FAIL`) | 스펙 `docs/superpowers/specs/2026-11-14-scalp-final-test-design.md`, 결과·실행 기록 `logs/research/scalp-final-test-*` - 판정 단계 C 는 실행 기록이 있으면 `--rerun` 없이 거부 |
| `scripts/swing_pool.py`, `swing_rules.py`, `research_swing.py` | 스윙 연구(사전 등록 판정): 업종 ETF 후보 풀·선택(종목 마스터 + 일봉) + 신호 규칙·후보 JSON(개발 중 바뀌는 파일) + 자산배분 결합 시뮬레이션·V1~V6·`--dev`/`--verdict` | 스펙 `docs/superpowers/specs/2026-11-16-swing-research-design.md`, 후보 `scripts/swing_candidate.json`(동결 뒤), 실행 기록 `logs/research/swing-*` - 판정은 실행 기록이 있으면 `--rerun` 없이 거부 |
| `strategy_builder/strategies/news.py`, `runtime/news_stance.py`, `runtime/news_auto.py`, `scripts/news_stance.py`, `.claude/commands/news.md` | 뉴스 스탠스(자산배분 전용, 2026-10-29~): 순수 로직(스탠스 형식·검증, 사건 세기, 변환표, 자산배분 비중 조정) + 파일 스토어·오늘 끄기·원자 저장 + 대시보드 '뉴스 자동 분석'(2026-11-27~, 설정 `news_auto`: 평일 09:10~15:00 대시보드 1분 루프가 `claude -p "/news --scheduled"` 실행·시도 기록·잠금) + CLI(`write`/`show`/`when`) + Claude Code `/news` 명령어 | 스탠스 `config/news_stance.json`(모의·실전 공용)·끄기 `config/news_override.<env>.json`, 이력·브리핑 `logs/news/`, 스펙 `docs/superpowers/specs/2026-10-22-news-stance-design.md`·자동 분석 `2026-11-27-news-auto-run-design.md`, 자동 분석 기록 `logs/news/auto-state.json`·`auto.lock`·`auto-날짜-HHMM.log`, 계약 MEMORY §3-9 |
| `strategy_builder/runtime/` | 운영 설정(`settings`)·프리셋·관심종목 후보(`universe`)·계좌 프로필·`BOT_STATE`·로그 파일·로그 분석·실제 체결 대조(`fills_report`)·디스코드 알림(`notify`) | 설정 `config/bot_settings.<env>.json`, 체결 `logs/<env>/fills-날짜.jsonl` |
| `strategy_builder/review/`, `scripts/review_backtest.py` | 시그널 검토기 (local 규칙 점수 / off) + 과거 리플레이 | 설정 `trade_reviewer` |
| `strategy_builder/envutil.py` | 환경변수 읽기 공용 함수 | 의존성 없음 (kis_auth 도 사용) |
| `dashboard/`, `run_dashboard.bat` | 관리 대시보드 (FastAPI + `static/` 단일 페이지 UI) | 봇은 `main.run_bot(stop_event, daily=True)` 로 서버 루프에서 실행 |
| `logs/`, `scripts/analyze_logs.py` | 분석용 로그(bot/errors/events-날짜.jsonl)·보고서 | git 제외, 테스트는 conftest 가 LOG_DIR 을 임시 폴더로 돌림 |
| `docs/` | `USER_GUIDE.md`(사용자용), `Architecture.md`(개발자용), `superpowers/specs/`(설계 스펙) | |
| `test_connection.py`, `test_order.py` | `.env` 기반 단독 스모크 스크립트 | pytest 대상 아님, 실제 API 호출 |
| `config/` | `kis_devlp.yaml`(앱키·계좌), `KIS날짜-<svr>`(토큰), `bot_settings.<env>.json` | 비밀값 포함, git 제외 |

## Build & Test Commands
- **Install**: `pip install -r requirements.txt -c constraints.txt` (`constraints.txt` = 검증된 정확한 버전, 올리면 테스트 후 갱신)
- **Git**: 2026-10-18 부터 git 저장소(`main` = 기준 스냅샷). 작업은 브랜치에서, 커밋 전 `git status` 로 config·.env·logs 가 빠졌는지 확인.
- **Run Dashboard**: `python -m dashboard --env demo` (8100) / `--env real` (8101), 또는 `run_dashboard.bat demo|real|both`. 계좌별 별도 프로세스 — kis_auth 가 프로세스당 계좌 하나인 전역 구조라서. 포트는 `.env` 의 `DASHBOARD_PORT_DEMO/_REAL`.
- **Run Bot (CLI, 하루 1세션)**: `python main.py` (`KIS_ENV=demo|real`, 기본 demo)
- **Run Tests**: `pytest` (`pytest.ini` → `tests/`만 수집, 네트워크 불필요)
- **Run Single Test**: `pytest tests/test_main.py -k kill_switch`
- **Coverage**: `pytest --cov --cov-report=term-missing` (`.coveragerc`: 브랜치 커버리지, 봇·대시보드·스크립트만. 현재 99.9% - 새 코드도 테스트로 덮는다). 여러 프로세스가 동시에 돌리면 `.coverage` 가 깨지므로 그때는 `COVERAGE_FILE` 을 따로 준다.
- **Lint**: `ruff check .` (규칙·제외 폴더는 `pyproject.toml` 의 `[tool.ruff]`: E9,F,B)
- **Type check**: `mypy` (`pyproject.toml` 의 `[tool.mypy]`: strict. `ignore_errors` 목록의 모듈은 고치는 대로 목록에서 뺀다)
- **CI**: `.github/workflows/ci.yml` - 푸시·PR 마다 ubuntu·windows 에서 위 검사 + `pytest --cov --cov-fail-under=99`
- **Docstring·Type hint check**: `ruff check --select D100,D101,D102,D103,D104,D105,D106,D107,ANN001,ANN002,ANN003,ANN201,ANN202,ANN204,ANN205,ANN206 main.py kis_auth.py strategy_builder dashboard scripts`
- **뉴스 스탠스 (Claude Code, 웹 검색)**: `/news [--scheduled | 뉴스 문장]` (`.claude/commands/news.md`) - 인자 없음 = 직접 전체 브리핑, `--scheduled` = 예약용 전체 브리핑, 그 밖의 글 = 직접 입력한 뉴스 한 건. 저장하면 모의·실전 봇이 바로 반영하므로 사용자가 요청할 때만 실행. 단, 사용자가 켠 대시보드 '뉴스 자동 분석'(설정 `news_auto`)과 사용자가 만든 평일 09:10 예약 작업이 실행하는 `/news --scheduled` 는 사용자 요청으로 본다(되묻지 않고 끝까지). 그 밖에 세션이 스스로 `/news` 를 시작하지 않는다.
- **뉴스 스탠스 CLI (KIS 호출 없음, 파일만)**: `python scripts/news_stance.py write <초안.json> [--source scheduled|manual]` (검증 → 원자 저장 → 이력) · `show [--env demo|real] [--json]` (상태·세기·반영 미리보기) · `when [--json]` (서울 시각·분석 구간·평가 대상 거래일)
- **Fills backfill (조회만, 실제 KIS 호출)**: `python scripts/fetch_fills.py --env demo --start YYYY-MM-DD [--end …]` → `logs/<env>/fills-날짜.jsonl` + 실제 vs 봇 추정 대조 (실전 `--env real` 은 사용자 지시가 있을 때만)
- **Replay (offline)**: `python scripts/scalp_backtest.py --ticks logs/<env>/ticks-날짜.jsonl --code <코드> [--profile real] [--preset <key> | --compare-presets | --grid k=v1,v2]`
- **Replay 여러 종목 (시장 국면·시장 스탠스 주입)**: `python scripts/scalp_backtest.py --profile real --all-codes --cap 100000 --ticks "logs/real/ticks-2026-10-2*" [--grid stance=0,1] [--per-day]` 또는 `--bars-days logs/real/bars --from YYYY-MM-DD --to YYYY-MM-DD` (1년 1분봉, 상대 비교용)

## Code Style & Architecture
- **Environment**: Python 3.11+, pandas 2.x, numpy 2.x, FastAPI + Pydantic v2.
- **Bot flow**: 폴링 매니저(`core/websocket_manager.py`, 종목당 `POLL_INTERVAL_SEC` 고정 주기) → `SignalClient.send_json` → `to_thread(on_tick)`(틱 기록) → `KillSwitch.check` → 전략 분기 → `OrderExecutor.execute_signal` → `kis_auth._url_fetch`.
  - `STRATEGY=scalp`(코드 기본, **동결** - 실전 미사용): `_on_tick_scalp` → `ScalpEngine.on_tick` → `_execute_scalp`(엔진에 기준 종목의 시장 국면·시장 스탠스를 주입, BUY 면 `_scalp_buy_block`: 짝 종목·주문 상한·국면 검토(5분 캐시)·비중·매수가능 → 주문 전 잔고·짝 계좌 보유·킬 스위치 재확인) → 주문 → `_scalp_order_filled` / `_scalp_order_failed`(잔고 전후 비교로 실제 체결 확인).
  - 오버나잇 다리(`overnight_enabled`, `STRATEGY=scalp` 세션 안): 구독 전 `_overnight_runner` → `overnight.run_overnight` 작업(아침 매도 → 15:12~15:18 매수, 주문은 `alloc_runner.RoundTrader`) → 세션 정리 때 `ovn_runner.stop()` → 폴링 정지 → `_stop_overnight`. 계약 MEMORY §3-10.
  - `STRATEGY=swing_rsi`: `generate_signal` → 매수 한도 → `TradeReviewer.review` → 1주 매수.
  - `STRATEGY=alloc`(2026-11-16~ 실전 운영 전략, 코드 기본값은 여전히 scalp): 신호 `ma120`(기본)·`composite`·`rotation`(상위 2·월말·늘 투자, 나눠 사기). 폴링 없이 `run_session` → `_run_session_alloc` → `alloc_runner.run_alloc_session`(아침 `make_plan` → 실행 시각 `rebalance`: 그 시점의 뉴스 스탠스로 비중 조정(위성 ETF 포함)·매도 먼저·상대 호가 지정가·30초 뒤 취소·재주문 3번·15:18 → 10분 `check_drawdown` → 마감 `end_of_day`). KIS 는 `KisAllocBroker` 한 곳. -3% 자동 킬 스위치 대신 낙폭 한도(`drawdown_halt`, 대시보드 '재개').
- **초단타 엔진 계약**: 엔진은 주문하지 않고 결정만 돌려준다. 실시간과 재생이 같은 엔진을 쓰므로 진입·청산·추가매수 규칙은 엔진에만 둔다. 결정을 내면 `pending`(BUY/SELL/ADD)을 세우고, 호출부는 반드시 `confirm_buy/confirm_sell/order_failed` 로 결과를 알린다(예외 경로 포함). 매도는 엔진 추적 수량으로 `verify_holding=False`, 대조는 하향만이고 **조회 실패를 0주로 취급하지 않는다** (`get_holdings_checked`/`fresh_holding_quantity` 는 실패 시 None).
  - **결과 불명 주문**(실행기 `attrs["uncertain"]`)은 다시 보내지 않고 `UnresolvedOrder` 로 엔진 `pending` 을 쥔 채 잔고·미체결로 확정한 뒤 알린다. 매도 전에는 잔고를 묻지 않는다(`_last_known_qty` 가 기준). 엔진 포지션이 바뀌면 `SignalClient._persist` 로 `config/bot_positions.<env>.json` 에 남기고, 세션 시작 때 `_sync_holdings_at_start` 가 계좌와 대조해 되돌린다(봇 기록 밖 보유는 건드리지 않음).
- **상태 기록**: 봇 코드는 `BOT_STATE`(runtime/state.py)에 상태·이벤트를 쓰고 대시보드는 읽기만 한다. 운영 설정은 `BotSettings.apply()` 가 main 모듈 전역을 갱신하는 방식이다. 설정 필드 추가 절차는 `docs/Architecture.md` §12.
- **AI 검토기**: 거부권만 가진다(수량·한도는 코드). 검토기 예외·일봉 조회 실패는 거절(fail-closed).
- **뉴스 스탠스 계약**: 어떤 실패(파일 없음·깨짐·오래됨·검사 실패·반영 예외)도 '스탠스 없음'(= 지금 전략)으로 돌아가고 주문 경로를 막지 않는다. 쓰기는 `scripts/news_stance.py write` 하나(봇과 같은 `parse_stance` 검증). Claude 는 등급만 쓰고 비중 숫자는 `strategies/news.py` 가 정한다. 위성 ETF 는 설정 `news_enabled` 일 때만 자산배분 대상. **자산배분 전용**(2026-10-29 - 초단타 반영 삭제, 초단타는 시장 스탠스): 실행기(`rebalance`)만 적용하고, 초단타·스윙 세션은 읽지 않는다. 계약·이유는 MEMORY §3-9.
- **시장 스탠스 계약** (2026-10-29): 초단타 스탠스는 기준 종목(`scalp_regime_ref`) 전일 종가 대비 등락률로 엔진이 정한다(`strategies/market_stance.py` 상수 - 급락 ≤ -2.5% 신규·추가 매수 중지, 약세 ≤ -1.0% 신규 진입 ×0.75 최소 1주, 히스테리시스). 엔진은 자기 `stance` 를 계산하고 **주입된 `market_stance` 만 적용**, main 이 기준 종목 엔진 값을 기준 종목 포함 모든 종목·섀도 변형에 넣는다(인버스 None). 실패(전일 종가 없음·09:00 전·기준 종목 없음) = 중립. 설정 `scalp_stance` 기본 꺼짐(사전 등록 평가, research-log §2-18). 계약·이유는 MEMORY §3-5.
- **env_dv**: `real`/`prod` = 실전, `demo`/`vps` = 모의. 판별은 `data_fetcher.is_real_env()`, TR_ID 는 `data_fetcher.tr_id_for("TTTC…", env_dv)`, 계좌 파라미터는 `data_fetcher.account_params(trenv)`.
- **주문·체결 조회 TR_ID**: `core/kis_tr.py` 한 곳 (예전 TTTC0802U/0801U·8001R / 새 TTTC0012U/0011U·0081R, `.env` `KIS_NEW_TR_IDS` 로 계좌별, 기본 예전). 새 TR_ID 를 켜기 전에 `scripts/order_smoke.py` 로 모의 확인.
- **KIS 호출**: 모든 REST 호출은 `kis_auth._url_fetch` 경유 (레이트 리밋·재시도·타임아웃·토큰 만료 재발급). 응답 숫자는 `data_fetcher._to_int/_to_float`. 실패 시 예외 대신 빈 DataFrame/dict (실패와 "없음"을 구분해야 하면 None 을 돌려주는 변형을 둔다).
- **Async**: 이벤트 루프에서 블로킹 KIS 호출 금지 → `asyncio.to_thread`. 스레드 간 공유 상태는 `threading.Lock`으로 보호.
- **환경변수**: 숫자·켜기/끄기 값은 `strategy_builder/envutil.py` 의 `env_int/env_float/env_bool/env_str` 로 읽는다 (잘못된 값·주석 값이면 경고 후 기본값, 범위 검사). `int(os.environ[...])` 직접 변환 금지 - import 시점 예외로 대시보드가 안 뜬다.
- **호가 단위**: `strategy_builder/core/ticks.py` 한 곳 (주식 표·ETF 규칙).
- **Signal**: frozen dataclass, `reason` 필수. 필드 변경 대신 새 인스턴스 생성.
- **Indicators**: RSI/ATR/ADX는 Wilder 평활(`_wilder`). 기간 부족 시 빈 Series 또는 `None` 반환. 루프가 필요하면 numpy 배열 사용.
- **Logging**: 라이브러리 모듈은 `logger = logging.getLogger(__name__)`만 사용. `logging.basicConfig`는 실행 진입점(`main.py`, `dashboard/__main__.py`)에서만.
- **Docstring·Type Hints**: 모든 모듈·클래스·함수(중첩 함수 포함)에 한국어 docstring 과 파라미터·반환 타입 힌트를 단다. 공개·비자명 함수는 요약 + `Args:`/`Returns:`/`Raises:`, 동작 이유가 비자명하면 한 줄 설명. 위 Docstring·Type hint check 가 깨끗해야 한다. FastAPI 엔드포인트 docstring 은 OpenAPI description 이 된다(요약은 함수 이름) - 첫 줄에 한 줄 요약, 이어서 오류 코드·부작용.
- **Tests**: 버그를 찾았는데 바로 고치지 않을 때는 `@pytest.mark.xfail(strict=True, reason="BUG: …")` 로 남긴다(고치면 strict 라 XPASS 로 실패 → 표시 제거). 비동기 테스트에서 `time.monotonic` 을 전역으로 바꾸지 않는다(asyncio 시계가 멈춰 멈춤). 공용 픽스처는 conftest(`fake_ka`·`client`·`real_ka`·`HttpResp`·자동 격리). 대시보드 TestClient 는 `dashboard_client(app)` 로 만든다(`/api` 는 `X-Dashboard-Client` 헤더·루프백 접속·허용 Host 가 필요 - 맨 `TestClient(app)` 은 403).
- **Windows 스크립트 인코딩**: `.bat` 은 **ASCII 전용**(주석·메시지 모두 영어). cmd 가 cp949 로 읽어 UTF-8 한글이 명령 조각으로 실행된다. `.ps1` 은 **UTF-8 BOM**(PowerShell 5.1). 파일 편집은 셸 heredoc 대신 Write/Edit 도구로 (heredoc 이 한글·`\n` 이스케이프를 깨뜨린다).

## Safety Rules
- `config/kis_devlp.yaml`, `.env`에는 실제 앱키·시크릿·계좌번호·디스코드 웹후크 주소가 있다. 내용을 출력할 때는 값을 마스킹한다. 테스트는 실제 디스코드를 부르지 않는다(conftest 가 `DISCORD_WEBHOOK_URL` 을 지우고 알림기를 뗀다).
- 실제 `kis_auth`를 import하면 설정 파일을 읽고, `ka.auth()`는 토큰 발급 시 KIS 알림톡을 보낸다. 테스트는 `tests/conftest.py`의 가짜 `kis_auth`(또는 임시 설정 폴더의 `real_ka` 픽스처)로만 돌린다.
- 실제 주문·인증 호출(`python main.py`, `test_order.py`, `scripts/order_smoke.py`(모의 1주 매수·매도) 등)은 사용자가 명시적으로 요청할 때만 실행한다. **실전(real) 계좌로는 사용자 지시 없이 어떤 호출도 하지 않는다.** `/news` 실행(웹 검색 + `config/news_stance.json` 쓰기)도 사용자가 요청할 때만 - 저장하면 모의·실전 봇이 바로 반영한다. 단, 사용자가 켠 대시보드 '뉴스 자동 분석'(설정 `news_auto`)과 사용자가 만든 평일 09:10 예약 작업이 실행하는 `/news --scheduled` 는 사용자 요청으로 본다(되묻지 않고 끝까지). 그 밖에 세션이 스스로 `/news` 를 시작하지 않는다.
- 실전 안전장치를 약화시키는 변경은 사용자 확인 없이 하지 않는다: 1회 주문 상한(설정 `max_order_amount`, 실전 기본 10만원·0 불가·올릴 때 '상한 변경' 확인, 최대치는 `.env` `MAX_ORDER_AMOUNT` 기본 100만원(실전 전용, 0·음수는 기본값) — 설정 저장 시·주문 직전 두 번 검사), 뉴스 스탠스 한도 3개(`news_tilt_max_pct`·`news_sat_each_pct`·`news_sat_max_pct`, 실전에서 올릴 때 '스탠스 한도 변경' 확인), '실전 시작' 확인, 실전 AUTO_START 금지, 킬 스위치 매수 차단(`halt_buys`).
- 대시보드 앱을 띄우는 임시 스크립트·측정 코드는 **반드시 `LOG_DIR` 을 임시 폴더로** 둔다. 안 그러면 실제 `logs/<env>/` 에 가짜 이벤트가 섞여 로그 분석이 오염된다.

## Token & Output Optimization Rules
- **Concise Responses**: Skip intros, outros, polite chatter, and conversational filler.
- **Diff-focused Output**: When modifying files, show only the changed code snippet or apply edits directly without reprinting entire unchanged files.
- **Targeted Reading**: Read specific referenced files (`@file`) instead of scanning whole directories unless explicitly instructed.
- **Self-Healing Loop**: Run tests (`pytest`), inspect error logs directly, fix the code, and re-run until passing without long verbal explanations.
- **Error Feedback Loop (운영 오류)**: 운영 중 오류를 고칠 때는 먼저 `python scripts/analyze_logs.py --env real --days 7` (모의는 `--env demo`, 또는 `logs/<env>/reports/report-*.md`)을 읽는다. 오류 유형의 `where`(모듈.함수:줄)와 스택 트레이스에서 시작해 수정하고, 같은 입력으로 재현하는 테스트를 추가한 뒤 고친다. `logs/<env>/errors-*.jsonl` 원본은 필요한 줄만 grep 한다.
- **로그 문구 계약**: `kis_auth._url_fetch`·`_NetState` 의 실패 로그 문구("KIS 요청 실패 <경로> | <예외> [×N] (<원인>…", "KIS HTTP <상태> <경로> | <본문>"(본문의 EGW002xx = 재시도 소진), "EGW00201")를 바꾸면 `runtime/log_analysis.py` 의 정규식도 함께 바꾼다. 막힌 매수 신호 이벤트("초단타 매수 신호 보류 <이름> <N>주 @ <가격>원 - <사유> (신호: …)", `main.SignalClient._note_buy_block`)는 `runtime/shadow_report._RE_BLOCK` 과 짝. 테스트에서 KIS GET 을 가짜로 바꿀 때는 `requests.get` 이 아니라 `ka._http_get`(연결 재사용 세션), POST 는 `ka.requests.post`.
- **전략 변경 검증**: 엔진·파라미터를 바꾸면 쌓인 틱으로 재생 백테스트를 돌려 전후 결과(거래 수·총손익·청산 사유)를 비교해 보고한다.
