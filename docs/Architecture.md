# 아키텍처

KIS Open API 자동매매 봇의 구조, 모듈 의존성, 데이터 흐름을 정리한 문서입니다. 운영 방법은 [USER_GUIDE.md](USER_GUIDE.md), 설계 결정의 이유는 [superpowers/specs/](superpowers/specs/)의 기능별 스펙을 보세요(MEMORY·research-log 는 공개하지 않는 개인 기록).

- 대상: 저장소 루트의 봇·대시보드 (`main.py`, `kis_auth.py`, `strategy_builder/`, `dashboard/`, `scripts/`)
- 제외: 독립 백테스터·KIS 공식 샘플 코드(공개 저장소에는 넣지 않음)
- 기준 시점: 2026-09-29

## 목차

1. [한눈에 보기](#1-한눈에-보기)
2. [모듈 지도](#2-모듈-지도)
3. [계층과 의존성](#3-계층과-의존성)
4. [프로세스·스레드 모델](#4-프로세스스레드-모델)
5. [데이터 흐름](#5-데이터-흐름)
6. [외부 인터페이스](#6-외부-인터페이스)
7. [저장소(파일)](#7-저장소파일)
8. [안전장치 계층](#8-안전장치-계층)
9. [설정 모델](#9-설정-모델)
10. [관측성: 상태·로그·분석](#10-관측성-상태로그분석)
11. [테스트 구조](#11-테스트-구조)
12. [확장 가이드](#12-확장-가이드)

---

## 1. 한눈에 보기

```mermaid
flowchart LR
    subgraph Browser["브라우저 (대시보드 UI)"]
        UI["static/index.html + app.js"]
    end
    subgraph Proc["대시보드 프로세스 (계좌당 1개: 모의 8100 / 실전 8101)"]
        API["dashboard/app.py<br/>FastAPI"]
        CTL["dashboard/controller.py<br/>BotController"]
        BOT["main.run_bot<br/>(asyncio task)"]
        STATE[("BOT_STATE<br/>LOG_BUFFER")]
    end
    KIS[("KIS Open API<br/>REST")]
    FILES[("config/ · logs/")]

    UI -- "HTTP 폴링 2~30초" --> API
    API --> CTL
    CTL -- "start/stop" --> BOT
    BOT -- "쓰기" --> STATE
    API -- "읽기" --> STATE
    BOT -- "kis_auth._url_fetch" --> KIS
    CTL -- "계좌·시세 조회" --> KIS
    BOT --> FILES
    API --> FILES
```

- 봇은 **REST 호가 폴링(종목당 1초)** 으로 시세를 받고, 초단타 엔진(`ScalpEngine`)이 진입·청산을 결정하면 시장가로 주문합니다.
- 대시보드는 봇을 **같은 프로세스의 asyncio 태스크**로 띄웁니다. 봇은 `BOT_STATE`에 쓰고 대시보드는 읽기만 합니다.
- `kis_auth`가 계좌를 프로세스 전역으로 들고 있으므로 **모의·실전은 별도 프로세스**입니다(`--env demo|real`).

## 2. 모듈 지도

| 모듈 | 줄 수(docstring 포함) | 역할 |
|---|---:|---|
| `main.py` | 2,517 | 봇 오케스트레이션: `SignalClient`(종목별 틱 처리·주문·결과 불명 주문 추적·잔고 대조·포지션 저장·시장 국면·시장 스탠스 주입 `_market_regime`/`_market_stance`·등급 바뀜 이벤트 `_note_stance`), `KillSwitch`(그날 기준·미체결 취소·재시도), 세션 루프(`run_session`/`run_bot`, 시작 대조·남은 포지션 보고·`close_of_day`, 기준 종목 전일 종가 60초 재시도 `_retry_stance_anchor`, 자산배분 세션의 뉴스 스탠스 60초 확인 `_poll_news`), 장 시간, 틱 기록 |
| `kis_auth.py` | 1,470 | KIS 인증(토큰 발급·재사용·재발급), 모든 REST 호출 관문 `_url_fetch`(레이트 리밋·재시도·타임아웃, 조회 연결 재사용), 연결 상태 `net_status`·끊김 로그 요약(`_NetState`), 응답 래퍼 |
| `strategy_builder/core/data_fetcher.py` | 1,350 | KIS 조회 함수(현재가·호가·일봉·분봉·잔고·매수가능·미체결·휴장일·뉴스·수급·취소, 워밍업용 오늘 시가·전일 종가 `get_day_anchor`). 실패 시 빈 값 반환 |
| `strategy_builder/core/order_executor.py` | 300 | 시그널 → 주문(order-cash). 시장가/지정가, 호가 반올림, 킬 스위치 매수 차단(`halt_buys`) |
| `strategy_builder/core/position_manager.py` | 160 | 잔고 캐시·보유수량 조회(`fresh_holding_quantity`: 실패 시 None) |
| `strategy_builder/core/websocket_manager.py` | 260 | 호가 폴링 매니저(이름과 달리 REST 폴링). 고정 주기, 종목별 태스크, 조회 실패가 이어지면 주기 늘림(`poll_wait`) |
| `strategy_builder/core/kis_tr.py` | 110 | 주문·체결 조회 TR_ID 선택 (예전 / 새 - `.env` `KIS_NEW_TR_IDS` 계좌별) + 새 TR_ID 의 추가 필드 |
| `strategy_builder/core/ticks.py` | 90 | KRX 호가 단위(주식 표·ETF 규칙) |
| `strategy_builder/core/signal.py` | 90 | `Signal`(frozen dataclass), `Action` |
| `strategy_builder/core/indicators.py`, `candlestick.py` | 2,230 / 860 | 기술 지표(Wilder RSI/ATR/ADX 등)·캔들 패턴 (스윙 모드·검토기 맥락) |
| `strategy_builder/strategies/scalper.py` | 1,150 | **초단타 엔진**: 순수 로직(주문 안 함). 진입·청산·추가매수·추세 보유·한도, 1단계 국면·시장 스탠스 적용, MFE/MAE 기록, 공용 가상 체결(`simulate_fill`) |
| `strategy_builder/strategies/market_stance.py` | 130 | **시장 스탠스 순수 로직**(2026-10-29): 기준 종목 전일 종가 대비 등락률 → 4등급(급락·약세·보합·강세) + 히스테리시스(`next_level`·`classify`), 등급별 1회 매수 배율 `MULTS`, 인버스 판별 `applies_to`. 엔진·main·재생이 같은 코드 |
| `strategy_builder/strategies/shadow.py` | 160 | **섀도(가상) 매매** `ShadowBook`: 종목별로 현재 설정·프리셋 엔진을 같은 틱에 붙여 가상 체결 (주문 없음), 시가·전일 종가·시장 국면·시장 스탠스를 변형에 넘김 |
| `strategy_builder/strategies/allocation.py` | 392 | **자산배분 순수 로직**(KIS 호출 없음): 추세 신호·점수(`ma120`/`composite`), 변동성 목표 비중, 정수 주식 수(`target_shares`), 반올림 목표 기준 재조정 주문(`rebalance_orders`), `AllocParams`/`AllocLimits`. 실행기와 `scripts/research_allocation.py` 가 공유. `rotation` 모드(2026-11-20): `ROTATION`·`rotation_weights`(월말 결정 상위 2·1/K)·`rotation_pick`(결정일·모멘텀·순위·지난달 선택)·`max_share`(모드별 종목 상한)·`target_weights(..., next_day)`. 연구 `s_alloc` 가족 `rotation:20:12` 가 같은 함수로 같은 비중을 낸다(`docs/superpowers/specs/2026-11-20-alloc-rotation-design.md`) |
| `strategy_builder/strategies/news.py` | 870 | **뉴스 스탠스 순수 로직**(KIS·파일 I/O 없음, 자산배분 전용 - 초단타 배율은 2026-10-29 삭제): 스탠스 형식(pydantic v2, `extra="forbid"`)·`parse_stance` 검증, `assessed_for`, 사건 세기·감쇠·요인 세기(자산배분 G), 변환표 `TILT_TABLE`·`SAT_TABLE`, 위성 종목 `SATELLITES`, 자산배분 비중 조정 `adjust_weights`·`check_adjusted`·`stance_weights`. 봇·`scripts/news_stance.py`·대시보드가 같은 코드로 검증·계산 |
| `strategy_builder/runtime/news_stance.py` | 420 | **뉴스 스탠스 파일 계층** `NewsStanceStore`(`view` = mtime 캐시 읽기 + 상태 `active`/`disabled_today`/`disabled`/`none`/`stale`/`invalid`, `poll` = 상태 바뀜 이벤트 한 번, 계좌별 '오늘 끄기' 파일), `write_stance`(검증 → 원자 저장 → `logs/news/stance-날짜.jsonl`). 전역 `NEWS` |
| `strategy_builder/runtime/news_auto.py` | 550 | **뉴스 자동 분석**(2026-11-27): 순수 `decide`(실행 창 평일 09:10~15:00·오늘 09:00 이후 스탠스 있으면 할 일 없음·하루 2번·30분 간격·실행 중·잠금)·`NewsAutoRunner.tick`(시도 기록 `logs/news/auto-state.json`·잠금 `auto.lock`·`claude -p "/news --scheduled"` 실행(20분 제한, 출력은 `auto-날짜-HHMM.log` 파일만, 자식 환경에서 `.env` 키 제거 - `CLAUDE_CODE_OAUTH_TOKEN` 만 남김)·성공 = 시작 뒤 작성된 스탠스·실패 = 이벤트+디스코드)·`status`(화면용 상태). 전역 `AUTO`. 계약 MEMORY §3-9 |
| `.claude/commands/news.md` | 340 | Claude Code `/news [--scheduled \| 뉴스 문장]` 명령어(프롬프트 - 웹 검색 → 사건 정성 평가 → 초안 → `scripts/news_stance.py write`). 봇 코드가 아니라 Claude Code 가 실행(대시보드 자동 분석 `news_auto` · Claude 앱 예약 작업 · 직접) |
| `strategy_builder/runtime/alloc_runner.py` | 1,250 | 주문 라운드 기반 클래스 `RoundTrader`(상대 호가 지정가 → 30초 → 우리 미체결 취소 → 새 잔고로 재주문, 결과 불명 확정, 라운드 체결 = 주문 방향의 잔고 변화, 나눠 사기 `split_buys`, 라운드 뒤 조회 실패 `unconfirmed` - 오버나잇과 공유) + **자산배분 실행기** `AllocRunner`(아침 계획·데이터 검사, 실행 시각 재조정 - 매도 먼저·상한, 낙폭 점검·청산, 마감 고점, **15:10 뉴스 스탠스 반영·위성 종목**), 세션 루프 `run_alloc_session`, KIS 어댑터 `KisAllocBroker`(data_fetcher·OrderExecutor, 실패를 None 으로 구분하는 `buyable_checked`) |
| `strategy_builder/runtime/overnight.py`, `overnight_report.py`, `overnight_names.py` | 860 / 170 / 15 | **오버나잇 다리**(2026-11-14, `strategy=scalp` 세션 안, 기본 꺼짐 - MEMORY §3-10): 상태 파일 `OvernightState`(`config/overnight_state.<env>.json` - 기록 수량·원가·누적 추정 손익·고점·정지·`last_buy_day`), 실행기 `OvernightRunner`(`RoundTrader` - 아침 매도·확인 못 한 매도 정산, 15:12 매수·120일선 판단 `trend_above`, 낙폭 정지), 세션 작업 `run_overnight`, 일일 보고서 '오버나잇' 절, 종목 이름표 `OVERNIGHT_NAMES`(의존성 없는 상수 - 보고서 절이 실행기 → kis_auth 를 끌어오지 않게) |
| `strategy_builder/runtime/alloc_state.py`, `alloc_report.py` | 150 / 80 | 자산배분 상태 파일 `AllocState`(`config/alloc_state.<env>.json`: 고점·고점을 잰 뉴스 설정·정지·마지막 재조정), 일일 보고서 '자산배분' 절(뉴스 스탠스·낙폭 고점 조정 줄 포함) |
| `strategy_builder/review/` | 515 | 시그널 검토기: `LocalReviewer`(규칙)·`PassThroughReviewer`(off), 맥락 생성, 판단 기록 |
| `strategy_builder/runtime/settings.py` | 740 | 운영 설정 `BotSettings`(검증·저장·`apply()`로 main 전역 갱신, 뉴스 스탠스 한도 `news_limits()`) |
| `strategy_builder/runtime/presets.py`, `universe.py` | 380 / 70 | 설정 프리셋 6종, 관심종목 후보 ETF 20개 |
| `strategy_builder/runtime/profile.py` | 130 | 계좌 프로필(demo/real): 포트·경로·주문 상한 기본값 |
| `strategy_builder/runtime/positions_store.py` | 150 | 봇 포지션 저장소 `PositionStore`(`config/bot_positions.<env>.json`): 엔진 포지션·결과 불명 주문·그날 킬 스위치 기준·실현손익 - 재시작 뒤 이어 가기 |
| `strategy_builder/runtime/session_watch.py` | 130 | 세션 루프 감시: KIS 연결 끊김·복구(`network` 경고 칩은 바로, 이벤트는 10초 넘게 이어진 끊김만), 프로그램 정지(PC 대기) 감지, 배터리 전환(`power` 경고 칩·전원 이벤트) |
| `strategy_builder/runtime/keep_awake.py` | 90 | 세션 동안 Windows 대기 방지(`SetThreadExecutionState`, `.env` `KEEP_AWAKE`), 전원 상태 읽기(`power_status` - `GetSystemPowerStatus`, 배터리·잔량) |
| `strategy_builder/runtime/state.py` | 320 | `BOT_STATE`(봇 상태·이벤트·자산 추이), `LOG_BUFFER`(최근 로그) - 스레드 안전 |
| `strategy_builder/runtime/logfiles.py`, `log_analysis.py` | 431 / 909 | 날짜별 JSONL 로그 기록, 오류 분석·보고서(파일별 증분 집계), 시세 수집 상태(틱 간격·공백·호가 조회 거부율, 보고서용) |
| `strategy_builder/runtime/fills_report.py` | 260 | 실제 체결 대조: `fills-날짜.jsonl`(장 마감 KIS 체결 내역) 쓰기·읽기, 종목별 FIFO 실제 손익(추정 수수료 차감) vs 봇 추정(events 매도 pnl) → 보고서 절·마감 요약 |
| `strategy_builder/runtime/notify.py` | 280 | 디스코드 웹훅 알림 `DiscordNotifier`(전용 스레드·큐, 중복 10분 1회, 재시도·429), `install`/`uninstall` 이 `BOT_STATE` 알림 콜백에 연결 |
| `strategy_builder/runtime/shadow_report.py` | 272 | 섀도 청산(shadow 파일)을 변형별로, 실제 매도(events)를 한 행으로 집계 → `/api/shadow`·보고서. 막힌 매수 신호(events `signal`)를 같은 종목·±3초의 '현재 설정' 가상 거래와 짝지어 사유별 집계(`blocked_summary`) → 보고서 |
| `strategy_builder/envutil.py` | 120 | 환경변수 읽기(잘못된 값 → 경고 후 기본값) |
| `dashboard/app.py` | 900 | REST API(뉴스 스탠스 `GET /api/news`·`POST /api/news/override` 포함)·정적 UI·요청 보호(Host·접속 주소·화면 헤더·Origin·토큰)·보안 헤더·응답의 로컬 경로 줄임 |
| `dashboard/controller.py` | 330 | 봇 태스크 수명주기, 설정 적용, 계좌·후보 시세 조회(캐시) |
| `dashboard/schemas.py` | 290 | Pydantic v2 요청·응답 모델 |
| `dashboard/static/` | – | 단일 페이지 UI(바닐라 JS, 빌드 없음) - '뉴스 스탠스' 접는 칸은 파일 유래 문자열을 모두 이스케이프하고 막대 위치는 `el.style` 로(CSP) |
| `scripts/` | – | `scalp_backtest.py`(틱 재생, `--fill maker` 지정가 가정, `--all-codes` 여러 종목 동시 재생 - 시장 국면·시장 스탠스 주입, `--bars-days` 1분봉 날들, `--cap` 1회 주문 상한), `analyze_logs.py`(로그 보고서), `review_backtest.py`(검토기 리플레이), `fetch_bars.py`(과거 1분봉 수집, `data_fetcher.get_minutes_on`), `research_horizon.py`(장기 보유 후보 워크포워드 평가, 오프라인), `fetch_daily.py`(자산배분 후보 ETF 장기 일봉, `data_fetcher.get_daily_range`), `research_allocation.py`(자산배분 전략 워크포워드, 낙폭 한도 내 수익 최대, 오프라인), `research_overnight.py`(오버나잇 사전 등록 평가, 오프라인), `research_intraday.py`(초단타 마지막 시험 - 사전 등록 판정 2026-11-14, 실행 기록으로 C 판정 실행을 세고 `--rerun` 최대 2번, 오프라인), `news_stance.py`(뉴스 스탠스 CLI - `write` 검증·저장, `show` 상태·세기·미리보기, `when` 시각 계산; KIS 호출 없음), `backup_data.py`(틱·섀도·이벤트·분봉·일봉·설정 zip 백업, 비밀값 제외), `install_autostart.ps1` |
| `run_dashboard.bat` | – | 실행 진입점(메뉴 또는 `demo`/`real`/`both`), ASCII 전용 |

## 3. 계층과 의존성

### 3-1. 계층

```mermaid
flowchart TB
    subgraph L4["진입점"]
        dash["dashboard/*"]
        scripts["scripts/*"]
    end
    subgraph L3["오케스트레이션"]
        main["main.py"]
    end
    subgraph L2["도메인"]
        strat["strategies/scalper"]
        review["review/*"]
        runtime["runtime/*"]
    end
    subgraph L1["인프라"]
        core["core/* (data_fetcher, order_executor,<br/>position_manager, websocket_manager)"]
        kis["kis_auth.py"]
    end
    subgraph L0["공용 유틸 (의존성 없음)"]
        env["envutil"]
        ticks["core/ticks"]
        sig["core/signal"]
        ind["core/indicators · candlestick"]
    end

    dash --> main
    dash --> runtime
    scripts --> strat
    scripts --> runtime
    scripts --> review
    main --> core
    main --> strat
    main --> review
    main --> runtime
    main --> kis
    runtime --> strat
    review --> ind
    strat --> ticks
    core --> kis
    core --> ticks
    core --> sig
    kis --> env
    runtime --> env
    review --> env
```

### 3-2. 의존성 규칙

- **아래로만 의존**합니다. `core`는 `runtime`·`review`·`main`을 모르고, `strategies/scalper`는 `core/ticks`만 씁니다(재생 백테스트가 KIS 없이 엔진을 돌릴 수 있는 이유).
- **`kis_auth` → `strategy_builder.envutil`** 만 허용됩니다. `strategy_builder/`에는 최상위 `__init__.py`가 없어(namespace package) `envutil`을 불러도 다른 모듈이 딸려 오지 않습니다.
- **`runtime.state` ↔ `runtime.logfiles`**: `state`가 모듈 수준에서 `logfiles.EXCLUDED_LOGGERS`를 쓰고, `logfiles`는 `state`를 **함수 안에서만** import 합니다(순환 방지).
- **보고서 절 모듈 ↔ `runtime.log_analysis`**: `fills_report`·`shadow_report`·`alloc_report`·`overnight_report`가 모듈 수준에서 `log_analysis`(`iter_jsonl` 등)를 쓰고, `log_analysis`는 이들을 **함수 안에서만** import 합니다(순환 방지 - 하루 보고서 끝 절은 `day_sections`가 절마다 예외를 막으며 부른다). 이 모듈들은 **`kis_auth`를 끌어오지 않습니다** - `scripts/analyze_logs.py`가 KIS 설정 없이 돌아야 해서, 오버나잇 이름표도 실행기(`overnight` → `alloc_runner` → `core.data_fetcher` → `kis_auth`) 대신 `overnight_names`에서 읽습니다(2026-11-20). 새 프로세스로 실행하는 테스트가 import 시도 자체(meta_path)와 절 내용을 봅니다 - `day_sections`가 import 실패도 한 줄 안내로 막고 실패한 import 는 `sys.modules`에서 빠져서, 종료 코드·`sys.modules` 만으로는 못 잡습니다.
- **`dashboard` → `main`**: 대시보드는 봇 모듈 전역(`bot.MAX_ORDER_AMOUNT`, `bot.REVIEW_LOG_PATH`, `bot.KillSwitch` 등)을 직접 참조합니다. 설정 적용도 `BotSettings.apply(main)`이 main 전역을 바꾸는 방식입니다.
- `runtime.settings` → `strategies`: 초단타 설정 필드를 `ScalpParams`로 매핑(`SCALP_FIELD_MAP`)하기 위해서입니다.

### 3-3. 모듈별 내부 의존 (AST 기준)

| 모듈 | 의존 |
|---|---|
| `main` | kis_auth, core(data_fetcher·indicators·kis_tr·order_executor·signal·websocket_manager), envutil, review(context·log), runtime(alloc_runner·fills_report·keep_awake·log_analysis·logfiles·news_stance·notify·positions_store·presets·profile·session_watch·state·settings), strategies(scalper·market_stance·news) |
| `dashboard.app` | dashboard.controller·schemas, main, review.reviewers, runtime(log_analysis·logfiles·news_auto·news_stance·presets·profile·settings·universe·state), strategies.news |
| `dashboard.controller` | kis_auth, main, core.data_fetcher, runtime(state·settings·universe) |
| `core.order_executor` | kis_auth, core(data_fetcher·kis_tr·position_manager·signal·ticks) |
| `core.data_fetcher` | kis_auth, core.kis_tr, envutil |
| `core.kis_tr` | envutil |
| `core.position_manager`, `core.websocket_manager` | core.data_fetcher |
| `strategies.scalper` | core.ticks, strategies.market_stance |
| `strategies.market_stance` | (표준 라이브러리만) |
| `strategies.shadow` | strategies(scalper·market_stance) |
| `review.reviewers` | envutil, review.context |
| `review.context` | core.indicators |
| `runtime.settings` | runtime.profile, strategies(scalper·news) |
| `strategies.news` | (pydantic·표준 라이브러리만 - KIS·파일 I/O 없음) |
| `runtime.news_stance` | envutil, runtime(profile·state), strategies.news |
| `runtime.news_auto` | envutil, runtime(news_stance·profile·state), strategies.news (python-dotenv 로 `.env` 키 이름만) - KIS 호출 없음 |
| `runtime.alloc_runner` | core(data_fetcher·signal), strategies(allocation·news), runtime(alloc_state·logfiles·news_stance·state) |
| `runtime.presets` | runtime.settings |
| `runtime.log_analysis` | runtime(logfiles·session_watch - 전원 이벤트 문구 상수만), envutil, (runtime(fills_report·shadow_report·alloc_report·overnight_report): 함수 안 - 순환) |
| `runtime.alloc_report` | runtime.log_analysis, strategies.news (위성 이름표) |
| `runtime.overnight_report` | runtime(fills_report·log_analysis·overnight_names) - 실행기 `overnight` 는 import 하지 않는다 |
| `runtime.overnight_names` | (없음 - 이름표 상수만) |
| `runtime.logfiles` | envutil, runtime.profile, (runtime.state: 함수 안) |
| `kis_auth`, `runtime.profile`, `runtime.keep_awake` | envutil |
| `runtime.positions_store` | envutil, runtime.profile |
| `runtime.fills_report` | runtime(log_analysis·logfiles) - log_analysis 는 함수 안에서 fills_report 를 부른다 |
| `runtime.notify` | envutil, runtime(profile·state), requests |
| `runtime.session_watch` | runtime.state (연결·전원 상태는 호출부가 kis_auth.net_status()·keep_awake.power_status() 로 넘긴다) |
| `scripts.scalp_backtest` | runtime(settings·presets·log_analysis·logfiles), strategies(scalper·market_stance) |
| `scripts.news_stance` | runtime(logfiles·news_stance·profile·settings), strategies.news - KIS 호출 없음, `.env` 만 읽는다 |
| `scripts.fetch_bars` | core.data_fetcher, kis_auth |
| `scripts.research_horizon` | runtime(log_analysis·logfiles) - 틱 파일 읽기(.gz 포함) |
| `scripts.research_allocation`, `scripts.backup_data` | (pandas·numpy·표준 라이브러리 만 - 봇 모듈 의존 없음) |
| `scripts.fetch_daily` | core.data_fetcher, kis_auth |
| `scripts.order_smoke` | kis_auth, core(data_fetcher·kis_tr·order_executor·signal) - 모의 1주 매수·매도 확인 |
| `scripts.fetch_fills` | kis_auth, core.data_fetcher, runtime.fills_report (함수 안 import - .env 를 먼저 읽는다) - 지난 체결 채우기 |

## 4. 프로세스·스레드 모델

```mermaid
flowchart TB
    subgraph P["python -m dashboard --env real (프로세스 1개 = 계좌 1개)"]
        subgraph Loop["asyncio 이벤트 루프 (uvicorn)"]
            HTTP["FastAPI 요청 처리"]
            RB["run_bot 태스크<br/>(세션 루프 2초 주기)"]
            PT1["폴링 태스크: 종목 A"]
            PT2["폴링 태스크: 종목 B"]
        end
        subgraph Workers["기본 스레드 풀 (asyncio.to_thread)"]
            W1["A.on_tick → 엔진 → 주문"]
            W2["B.on_tick → 엔진 → 주문"]
            W3["호가 조회 get_orderbook"]
            W4["계좌·시세 조회 (대시보드)"]
        end
    end
    PT1 -- "to_thread" --> W3
    PT1 -- "to_thread + shield" --> W1
    PT2 -- "to_thread + shield" --> W2
    HTTP -- "to_thread" --> W4
```

| 실행 단위 | 하는 일 | 규칙 |
|---|---|---|
| 이벤트 루프 | HTTP 요청, 세션 루프, 폴링 스케줄 | **블로킹 KIS 호출 금지** → 모두 `asyncio.to_thread` (휴장일 조회 포함) |
| 폴링 태스크(종목당 1개) | `POLL_INTERVAL_SEC`(기본 1초) **고정 주기**로 호가 조회 → `send_json` | 조회·처리 시간을 빼고 남은 만큼만 대기. 조회 실패가 이어지면 주기를 1·2·4·5배로(`poll_wait`, 성공하면 원래대로). 연속 3회 전송 실패 시에만 구독 해제 |
| 워커 스레드 | `SignalClient.on_tick`: 킬 스위치 확인 → 엔진 → 주문 → 결과 통지 | 한 종목의 틱은 순차(이전 틱 처리를 기다림), 종목끼리는 병렬 |
| 봇 시작 인증 | `run_bot` → `_auth_with_retry` → `ka.auth` | 실패 원인 `ka.auth_failure()` 가 일시 장애(네트워크·5xx·EGW00133)면 60초 간격 최대 `KIS_AUTH_START_RETRIES` 번, 아니면 바로 SystemExit(원인별 문구) |
| 세션 시작 | 장 시작 대기(30초 간격) → **장 시작 뒤 `OPEN_SETTLE_SEC`(60초) 시세 안정 대기** → 종목별 워밍업·구독 | 장 시작 직후 20~40초는 KIS 현재가·1분봉·일봉 시가가 전일 값일 수 있다(2026-10-12 실측). 그때 시가를 잡으면 1단계 일간 국면이 종일 켜진다 |
| 세션 루프(2초) | 장 마감·킬 스위치·정지 확인, `kill_switch.check`, 연결 상태(`session_watch.watch_network`)·배터리 전환(`session_watch.watch_power`) 감시 | 세션 동안 `keep_awake(True)` - 같은 이벤트 루프 스레드에서 끝에 `keep_awake(False)` (Win32 실행 상태는 부른 스레드에 걸림) |
| 멈춤 감시(1초, 세션 동안) | 프로그램 정지·PC 대기(`session_watch.start_pause_watch` → `watch_pause`) | 세션 루프와 따로 도는 작업 - 세션 루프는 `kill_switch.check` 의 KIS 조회를 기다리므로 그 간격으로 재면 느린 응답이 멈춤처럼 보인다(2026-11-10). 초단타·자산배분 세션 모두, `finally` 에서 `stop_pause_watch` |
| 세션 종료 | 폴링 중지 → **처리 중인 틱 대기(최대 30초)** → 정리·알림 | 폴링을 취소해도 워커 스레드의 주문은 끝까지 간다 (`SignalClient._inflight`) |

**공유 상태와 보호**

| 상태 | 쓰는 쪽 | 보호 |
|---|---|---|
| `kis_auth` 레이트 리미터 | 모든 KIS 호출 | `_rate_lock` (최소 간격 실전 0.05초·모의 0.5초). 원장 한도(EGW00215) 대기는 계좌 계열(`/trading/`)만 따로 (`_ledger_next_call`) |
| `kis_auth` 조회 연결 (`requests.Session`) | 모든 GET (`_http_get`) | urllib3 연결 풀(스레드 안전, 16개). 주문 POST 는 세션을 쓰지 않는다(`_http_post`) |
| `kis_auth` 연결 상태 (`_NetState`) | 모든 KIS 호출 → 세션 루프·로그 | 내부 잠금, 로그는 잠금 밖에서 |
| `kis_auth` 토큰 발급 | 봇 시작·대시보드 조회·재발급 | `_auth_lock` + 실패 후 60초 대기 |
| 잔고 캐시(10초) | 킬 스위치·대조·주문·대시보드 | `_balance_cache_lock` + 단일 조회(`_balance_fetch_lock`, 호출 간 최소 1초) + 세대 번호 + fresh 조회 공유(요청 뒤 시작된 결과) + 실패 공유(줄 서 있던 호출은 앞 조회의 실패를 받는다, 실패 수로 판단) |
| `KillSwitch` | 모든 종목 워커 | `_lock` (잔고 조회는 잠금 밖) |
| `BOT_STATE` / `LOG_BUFFER` | 봇 스레드 / 로깅 | 내부 잠금, 크기 제한(자산 2,000점·이벤트 300·로그 1,000줄) |
| 뉴스·수급 캐시 | 검토기 | 잠금 + 종목별 단일 조회, 빈 결과는 캐시 안 함 |
| 짝 종목 확인 | 두 종목 워커 | 엔진이 결정과 동시에 `pending`을 세우고, `confirm_buy`는 포지션을 먼저 세운 뒤 `pending`을 푼다 |
| 시장 국면·시장 스탠스 | 기준 종목 워커가 쓰고 모든 종목 워커가 읽음 | 잠금 없음 - 엔진이 `regime`·`stance`(frozen `MarketStance`)를 통째로 바꾸므로 한 번 읽어 지역 변수로 쓴다. 전일 종가 재시도 값은 세션 루프가 `offer_anchor`(잠금 `_anchor_lock`)로 두고 기준 종목 틱 스레드가 `_take_anchor` 로 꺼내 엔진에 넣는다. 세션 루프는 기준 종목의 가상 엔진 dict 를 돌지 않는다(틱 스레드가 설정 변경 때 고친다) |
| `PositionStore` (봇 포지션 파일) | 종목 워커(체결·대조·결과 확인)·세션 시작/종료 | 내부 잠금 + 통째로 원자 저장 (실패는 로그만) |

## 5. 데이터 흐름

### 5-1. 시세 → 결정 → 주문 (초단타)

```mermaid
sequenceDiagram
    autonumber
    participant WS as 폴링 매니저
    participant C as SignalClient (워커)
    participant KS as KillSwitch
    participant E as ScalpEngine
    participant PM as PositionManager
    participant OE as OrderExecutor
    participant K as kis_auth._url_fetch

    WS->>K: 호가 조회 (inquire-asking-price-exp-ccn)
    WS->>C: send_json(호가) → to_thread(on_tick)
    C->>C: BOT_STATE 갱신 · 틱 기록(ticks-날짜.jsonl)
    C->>KS: check() (10초마다 총평가금액)
    alt 킬 스위치 발동
        KS->>OE: 보유 전량 시장가 매도 · halt_buys=True
    end
    C->>PM: (보유 중, 30초마다) 잔고 대조
    C->>E: market_regime·market_stance 주입 (기준 종목 엔진 값) → on_tick(ts, 가격, 잔량, 매수1, 매도1)
    E-->>C: 결정 없음 / BUY / SELL (pending 설정)
    opt BUY
        C->>C: 시작 잔고 대조 여부·하루 손실 한도(앞 세션 포함)·짝 종목·주문 상한(매도1 기준)·국면 검토(5분 캐시)·비중·매수가능
        C->>PM: 주문 전 보유수량(fresh)
        C->>C: 짝 계좌 보유 · 킬 스위치 재확인
        C-->>E: 막히면 order_failed(대기) + signal 이벤트·로그 (같은 사유 10분에 1회)
    end
    Note over C: SELL 은 잔고를 다시 묻지 않는다 - 마지막 확인 수량(_last_known_qty)이 결과 확인 기준
    C->>OE: execute_signal(시장가, verify_holding=False)
    OE->>K: order-cash (TTTC0802U/0801U, 모의는 V)
    alt 접수 성공
        C->>E: confirm_buy / confirm_sell
    else 확정 실패 (거부 응답·연결 단계 실패, attrs uncertain=False)
        C->>E: order_failed(매수 10초·매도 2초) · 매도면 계좌가 이미 적으면 reconcile(손익 기록)
    else 결과 불명 (응답 대기 중 타임아웃·끊김)
        C->>PM: 1초 뒤 보유수량 다시 조회
        alt 잔고가 바뀜
            C->>E: confirm_* (응답 없음, 잔고로 확인 · 매도 일부면 체결분 기록 후 나머지 재매도)
        else 모름·그대로
            C->>C: UnresolvedOrder - 엔진 pending 유지 (이 종목 새 주문 없음)
            loop 틱마다 5초 간격
                C->>PM: 보유수량 → 체결이면 confirm_*
                C->>K: 10초 지나도 그대로면 미체결 조회 → 이 종목 주문 없을 때만 order_failed
            end
            C->>C: 2분 넘게 모르면 오류 이벤트·경고 칩 (한 번)
        end
    end
    C->>C: BOT_STATE 이벤트 · 대시보드 표시 · PositionStore 저장
```

### 5-2. 초단타 엔진 상태

```mermaid
stateDiagram-v2
    [*] --> 대기
    대기 --> 매수주문중: 진입 조건 충족 (pending=BUY)
    매수주문중 --> 보유: confirm_buy
    매수주문중 --> 대기: order_failed (재시도 대기)
    보유 --> 매도주문중: 청산 조건 (pending=SELL)
    보유 --> 추가주문중: 추가매수 조건 (pending=ADD)
    추가주문중 --> 보유: confirm_buy (합산·본전 손절선)
    추가주문중 --> 보유: order_failed (추가만 대기)
    매도주문중 --> 대기: confirm_sell (청산 후 대기)
    매도주문중 --> 보유: order_failed (매도 재시도 간격)
    보유 --> 대기: reconcile (잔고 2회 연속 0, 현재가로 손익 기록)
    매수주문중 --> 결과확인중: 응답 없음 + 잔고로 모름
    매도주문중 --> 결과확인중: 응답 없음 + 잔고로 모름
    결과확인중 --> 보유: 잔고로 매수 체결 확인
    결과확인중 --> 대기: 잔고로 매도 체결 확인 / 미체결 확인(매수)
    결과확인중 --> 보유: 미체결 확인(매도 재시도)
```

- **결과확인중** 은 엔진 상태가 아니라 호출부(`SignalClient._unresolved`)가 엔진 `pending` 을 풀지 않고 쥐고 있는 상태다. 엔진 계약(결정 → `confirm_*`/`order_failed`)은 그대로이고, 알리는 시점만 확정 뒤로 미룬다.
- **재시작 이어 가기**: `SignalClient._persist` 가 체결·대조·결과 불명 때마다 `PositionStore` 에 적고, 세션 시작 때 `_sync_holdings_at_start`(구독 전, 3번 재시도 → 실패면 종목별로 틱에서 `_retry_sync`, 그 전에는 신규 매수 보류)가 계좌 보유와 대조해 `restore_position` 으로 되돌린다. 저장된 포지션은 min(저장 수량, 보유) 만 받아들이고, 봇 기록 밖 보유는 건드리지 않는다. 결과 불명 주문은 이때 주문 전 수량과 비교해 확정한다.

- **스테이지 1 (국면)**: `_update` 가 매 틱(seed 포함) 분별 가격·시가를 기록하고 `_update_regime` 이 종목 자체 `regime`(일간: 시가 대비, 시간: 60분 전 대비, 히스테리시스 `REGIME_RELEASE`)을 갱신. 호출부가 넣는 `market_regime`(main: `_market_regime()` = `REGIME_REF` 클라이언트 엔진의 `regime` 을 읽기만) 과 합친 `down_regime()` 이 있으면 `_entry_gate` 가 신규·추가매수를 막고, `regime_exit` 면 `_exit_reason` 이 손실 포지션을 "하락 국면 청산". 국면 필드는 `PRESET_FIELDS` 밖 → 모든 프리셋·섀도 프리셋 변형에 같은 값. 워밍업은 `get_day_anchor`(일봉 5봉 응답 하나 - 오늘 행 시가, 오늘 앞 마지막 행 종가)→`set_day_open`(날짜와 함께 `_given_open` 에 남겨 첫 틱·seed 의 날짜 초기화가 지우지 않음)·`set_prev_close`(같은 방식), 분봉 2쪽(60분). 시가를 못 받으면 첫 정규장 가격(seed 분봉 또는 틱)이 시가가 되므로, 세션은 장 시작 뒤 `OPEN_SETTLE_SEC` 이 지나야 연다(그 전 값은 전일 값일 수 있음). 섀도 변형의 `market_regime` 은 기준 종목의 **같은 변형** 가상 엔진 국면(`_shadow_market_regimes`). 재생 CLI 는 단일 종목이면 시장 기준 없이 종목 자체만 보고(그날 1분봉 파일이 있으면 09:00 봉 시가·첫 틱 이전 봉으로 시작 - `load_anchor`), `--all-codes` 면 그날 모든 종목 틱을 시각 순(같은 시각은 기준 종목 먼저)으로 함께 돌리며 실시간과 같게 `market_regime`(기준 종목 제외)·`market_stance`(기준 종목 자신은 `self_stance`, 인버스는 종목명 `applies_to`)를 넣고, 매수는 main 순서대로 짝 종목(`replay_pairs` - 명시 짝 + 알려진 인버스 짝, 짝이 보유·주문 중이면 5초 대기)·1회 주문 상한(`--cap`)을 본다(`run_market`). 전일 종가·시가는 `MarketData`(일봉 CSV 폴더 + 1분봉 후보 폴더 `bars_dirs`, 한 번 읽음)가 일봉 → 전날 분봉 → 전 틱 파일 근사(15:00 이후 틱) 순으로 찾되, 그 날짜가 전 거래일로 확인될 때만 쓴다(사이 평일이 다른 자료에 없고 앞뒤로 자료가 있으면 휴장).
- **시장 스탠스** (2026-10-29, `ScalpParams.stance`, 기본 꺼짐): `_update` 의 날짜 초기화가 `set_prev_close` 로 받은 전일 종가를 같은 날이면 되살리고 `stance` 를 비운 뒤, 09:00 이후 틱마다 `market_stance.classify(가격, 전일 종가, 직전 등급)` 로 자기 `stance` 를 계산한다(플래그와 무관 - 섀도 켬/끔 비교·재생 등급 표용). **적용은 주입된 `market_stance` 만**: `_entry_gate` 가 급락이면 "시장 스탠스 급락 (전일 대비 -3.00%)" 으로 신규·추가매수를 막고, 신규 진입 수량은 `max(1, (1회 금액 × 배율 + 1e-6) // 가격)`이고, 배율로 늘었으면 그 몫만 `position_limit_amount` 안으로 자른다(원래 수량 아래로는 안 줄임). 추가매수(직전 수량 × `add_ratio`)·청산에는 배율이 없다. main 은 기준 종목 클라이언트 엔진의 `stance` 를 **기준 종목 자신 포함** 모든 종목에 적용하고(이름에 '인버스' 면 None, 기준 종목이 관심종목에 없으면 None), 실제 엔진이 그 틱에 쓴 값을 섀도 모든 변형에 넘긴다(켬/끔은 변형 파라미터가 가른다). 다른 종목에는 `_market_stance()` 로 틱 앞에서 넣고, 기준 종목 자신은 `self_stance` 를 켜 엔진이 `_update` 에서 그 틱에 계산한 자기 등급을 쓴다(2026-10-30 - 예전엔 직전 틱 값이라 다시 받은 전일 종가가 처음 들어간 그 틱에 '없음'으로 샀다). 전일 종가를 워밍업에서 못 받았으면 세션 루프가 `STANCE_ANCHOR_RETRY_SEC`(60초)마다 `to_thread` 로 찾은 클라이언트의 코드로 다시 받아 `offer_anchor` 로 두고, 기준 종목 틱 스레드가 `_take_anchor` 로 꺼내 그 틱의 날짜로 엔진·섀도에 넣는다(엔진 상태는 자기 틱 스레드에서만 바꿈). 필요 여부(`_stance_needed`)는 실제 켬 또는 섀도 켜짐으로만 본다(가상 엔진 dict 를 돌지 않음), 재조회 예외는 삼킨다(실패 = 중립). 등급이 바뀌면(켬일 때만) 기준 종목 틱 뒤 `_note_stance` 가 system 이벤트·INFO 로그("시장 스탠스 보합→약세 (KODEX 200 전일 대비 -1.02%) - 초단타 1회 매수 ×0.75", 외부 알림은 급락 들어감·풀림만)를 내고, `_scalp_state` 가 종목 행에 `stance`(등급·배율·전일 대비)를 실어 대시보드 경고 칩이 된다.
- **진입(momentum)**: 가격 > 직전 `breakout_sec` 고가 + `breakout_min_ticks` 칸(1 이면 1칸), 직전 구간 고저폭 ≥ `min_range_ticks` 칸(0 = 끔), 가격 ≤ 추세 EMA × (1 + `max_chase_pct`%)(0 = 끔), 빠른 EMA > 느린 EMA, 매수/매도 잔량비 ≥ 하한, 가격 > 추세 EMA, 스프레드 ≤ 상한, 시간·횟수·쿨다운·연속 손실 중지(`max_consecutive_losses` 0 = 끔, 꺼져 있으면 걸린 중지도 무시) 통과. 돌파 폭·구간 폭·추격 한도는 신규 진입만 - 추가매수(`_add_decision`)는 `_momentum_block(entry=False)` 로 돌파·EMA·잔량비만 본다. `_entry_gate`(1단계 하락 국면, 호가 1칸 비용 `max_tick_pct`)는 신규 진입과 추가매수에 공통, 청산에는 영향 없음. `max_tick_pct` 는 `PRESET_FIELDS` 밖이라 프리셋 전환·섀도 프리셋 변형에서도 현재 설정 값을 유지. (진입 금지 구간 `no_entry_windows` 는 2026-10-21 삭제 - 예전 설정 파일 값은 `settings.REMOVED_FIELDS` 로 버린다.)
- **청산**: 장 마감 정리 → 익절(추세 보유 중이면 생략) → 손절 → 본전 청산(추가매수 후) → 트레일링 → 평균 회복(reversion) → 보유시간(추세 보유 중이면 `targets.trend_hold_sec` = 보유시간 × `trend_hold_mult` 까지 연장, 진입 시 고정).
- **폭**: `exit_targets(entry)` = max(설정 %, 호가 칸 하한). 진입 시 `Position.targets`에 고정. `vol_window_min > 0` 이면 설정 % 대신 `recent_vol_pct()`(on_tick 이 만든 1분 봉 고저폭 평균, seed 분봉 제외) × 배수를 설정 %의 `VOL_BAND`(0.5~3배)로 자른 값을 쓴다. 봉이 창의 절반 미만이면 설정 %.
- 엔진은 **주문하지 않습니다.** 실시간(`main`)과 재생(`scripts/scalp_backtest.py`)이 같은 코드를 씁니다.

### 5-3. 킬 스위치

1. 그날 첫 총평가금액 조회 성공값을 기준(baseline)으로 삼고 `PositionStore` 에 저장합니다(`on_baseline`) - 같은 날 재시작하면 그 기준을 이어 씁니다.
2. 10초마다(잠금 밖에서) 조회해 손실률이 `kill_switch_loss_pct` 이상이면 발동합니다. 틱 처리뿐 아니라 세션 루프(2초)도 점검을 불러 시세가 끊겨도 돕니다. 대시보드 **수동 발동**(확인 문구 "전량매도")도 같은 경로입니다.
3. 발동: `triggered=True`, `executor.halt_buys=True` → 미체결 주문 전부 취소 → 잔고(`get_holdings_checked`, 실패면 3번) 전량 시장가 매도(`verify_holding=False`, 종목마다 실패 시 잔고를 다시 보고 3번까지, 종목별 예외 격리) → 남은 보유를 다시 확인해 오류 이벤트 → `last_failed` → `KILL_SWITCH_EVENT` → 세션 종료. 서비스 모드여도 재시작하지 않습니다.
4. 세션 밖(장 시작 대기·장 마감 뒤 다음 날 대기)의 수동 발동은 일회용 킬 스위치로 청산한 뒤 컨트롤러가 봇을 직접 멈추고 `kill_switch` 상태로 둡니다(종료 신호를 볼 세션이 없어서).
5. 자산배분(`STRATEGY=alloc`) 세션은 자동 점검(`check`)을 부르지 않습니다 - 대신 낙폭 한도(5-7). 킬 스위치 객체는 수동 '전량매도'용으로만 `_active_kill_switch` 에 걸어 둡니다.

### 5-7. 자산배분 세션 (`STRATEGY=alloc`)

`run_session` 첫머리에서 `_run_session_alloc` 으로 갈라집니다(호가 폴링·`SignalClient`·틱/섀도 기록·포지션 저장소 없음).

```mermaid
flowchart TD
    A[장 시작 대기 OPEN_SETTLE_SEC] --> B{state.halted?}
    B -- 예 --> H[drawdown_halt 반환 - 재개 전 매매 안 함]
    B -- 아니오 --> C[대상 밖 보유 알림]
    C --> L{2초 루프 - 장중}
    L --> P[계획 없으면 make_plan<br/>get_daily_range 어제까지 → 데이터 검사 → target_weights<br/>실패 시 600초 뒤 재시도]
    L --> R[실행 시각 ≤ 지금 < 15:18 · 오늘 미실행<br/>rebalance: 계좌 → 대상 종목 남은 미체결 취소 → 호가 → target_shares → rebalance_orders<br/>→ 상한·총 매매 한도 → 매도 라운드 → 매수 라운드]
    L --> D[600초마다 check_drawdown<br/>한도면 미체결 취소 → 전량 매도 → halt_buys → state.halt]
    D -- 발동 --> H
    L -- 장 마감·날짜 바뀜 --> M[못 한 재조정 이유 한 번<br/>_missed_rebalance_note]
    M --> E[end_of_day 고점 갱신 → close_of_day 세션 날짜 보고서 + 자산배분 절]
```

- 라운드: 상대 호가 지정가(`KisAllocBroker.place` = `Signal(strength 0.5, target_price)`, 매도 `verify_holding=False`) → `FILL_WAIT_SEC` 30초 → `pending()` 으로 우리 미체결 취소 → 새 잔고로 남은 수량 → 최대 `REORDER_MAX` 3번, `EXEC_DEADLINE` 15:18. 결과 불명 주문은 미체결·잔고로 확정(안 보이면 30초 더 기다려 다시 확인)한 뒤에만 다시 보내고, 확인 못 하면 그 종목은 그날 막습니다.
- 자산(낙폭·예산 기준) = KIS 총평가 − 대상 밖 보유 평가액. 예산 = min(`alloc_budget`, 자산).
- 상태 파일(`AllocState`)에는 고점(+ 그 고점을 잰 `news_enabled`)·정지·`last_rebalance` 만 - 매일 목표 vs 계좌로 다시 계산하므로 포지션을 저장하지 않습니다.
- 루프는 날짜가 바뀌면(밤새 PC 대기 뒤 다음 날 깸) 장 마감처럼 끝나고, `_run_session_alloc` 이 장 시작 때 정한 세션 날짜(`main._session_day`)로 `close_of_day(day)` 를 부릅니다. `run_bot` 의 마감 뒤 대기도 그 날짜 기준이라 다음 날 아침에 끝난 세션이면 곧바로 그날 세션을 엽니다.
- `run_bot` 은 `drawdown_halt` 면 반복하지 않고 멈춥니다(킬 스위치와 같은 결정). 대시보드 `POST /api/alloc/resume`('재개')이 고점을 지금 자산으로 다시 잡고 정지를 풉니다.

### 5-4. 설정 변경

```mermaid
sequenceDiagram
    participant UI as 설정 창
    participant API as PUT /api/settings
    participant S as BotSettings
    participant CTL as BotController
    participant M as main 전역

    UI->>API: 폼 값 (+ 실전 확인 문구 confirm, 여러 개는 쉼표)
    API->>S: from_dict (REMOVED_FIELDS 버림) → validate → validate_for_profile
    API->>API: 실전: 상한·자산배분 상한 인상 "상한 변경", 자산배분 예산 인상 "예산 변경", 뉴스 스탠스 한도(news_tilt_max_pct·news_sat_each_pct·news_sat_max_pct) 인상 "스탠스 한도 변경", alloc 전환 "자산배분 전환"
    API->>CTL: update_settings(new)
    CTL->>S: save (임시 파일 → os.replace)
    CTL->>M: apply(main) - WATCHLIST, SCALP_PARAMS, PAIRS, MAX_ORDER_AMOUNT ...
    Note over M: 엔진은 매 틱 SCALP_PARAMS 를 다시 읽음 (즉시 반영)<br/>관심종목·전략·검토기는 재시작 후 반영
```

프리셋 버튼은 폼에 값을 채우기만 하고, 저장은 같은 PUT 경로를 거칩니다(실전 규칙을 우회하지 않음). 실전 확인 문구가 걸린 변경 목록은 `dashboard/app.py` 의 `_guarded_changes` 한 곳이고, 올릴 때만 요구하며 여러 개가 필요하면 쉼표로 함께 받습니다 - 상한 `상한 변경`, 자산배분 예산 `예산 변경`, 뉴스 스탠스 한도 세 개 `스탠스 한도 변경`, 자산배분 전환 `자산배분 전환`. 뉴스 스탠스를 켜고 끄는 변경(`news_enabled`)은 확인이 없습니다.

### 5-5. 인증과 호출 (`kis_auth`)

```mermaid
flowchart LR
    call["data_fetcher / order_executor"] --> uf["_url_fetch"]
    uf --> hdr["_getBaseHeader<br/>(만료 10분 전이면 reAuth)"]
    uf --> rl["레이트 리미터<br/>(_rate_lock, 최소 간격 +<br/>계좌 계열은 원장 한도 대기)"]
    rl --> req["조회: _http_get (Session, 연결 재사용)<br/>주문: _http_post (새 연결)<br/>timeout=(연결 3초, 응답 10초)"]
    req -->|"200"| ok["APIResp"]
    req -->|"EGW00201 (조회는 EGW00215도)"| retry["백오프 후 재시도 (최대 3회)"]
    req -->|"EGW00123/121 토큰 만료"| reauth["강제 재발급 1회<br/>(저장 토큰 안 씀) 후 재시도"]
    req -->|"타임아웃·연결 오류"| err0["APIRespError(0, sent=False/None)<br/>재시도 안 함 (주문이 접수됐을 수 있음)"]
    req -->|"기타 HTTP 오류"| errN["APIRespError(msg_cd)"]
    err0 --> net["_NetState.failure<br/>(3회 연속이면 '끊김', 이후 1분 요약)"]
    ok --> nok["_NetState.success<br/>(끊겨 있었으면 '복구' 한 줄)"]
    errN --> nok
```

- 토큰: `config/KIS{날짜}-{prod|vps}`에 서버별 저장, 만료 10분 이내면 재발급. 발급은 잠금으로 직렬화, 실패 후 60초 대기. 만료·무효 응답으로 하는 강제 재발급(`reAuth(force=True)` → `auth(force=True)`)은 저장된 토큰을 다시 쓰지 않습니다.
- 연결: 조회(GET)는 `requests.Session` 하나로 연결을 다시 씁니다(매 요청 DNS·TCP·TLS 를 새로 하지 않음). 주문(POST)은 매번 새 연결 - 오래 쉰 연결이 끊겨 주문이 나갔는지 애매해지지 않게. 연결 실패(DNS·거부·연결 시간 초과)는 `sent=False`(주문이 안 나감), 그 밖의 네트워크 오류는 `sent=None`(불명) - 결과 불명 주문 처리(§5-1)의 근거입니다.
- 연결 상태: 응답 없는 실패가 3번 이어지면 '끊김'(`net_status()["down"]`, 원인 `dns`·`refused`·`connect_timeout`·`read_timeout`·`ssl`·`reset`·`other`). 끊긴 동안 실패는 경로·예외·원인별로 세어 1분마다 `KIS 요청 실패 <경로> | <예외> ×N (<원인>, 최근 S초)` 한 줄, 응답이 하나라도 오면 `KIS 연결 복구 - 끊김 X분 Y초, 실패 N건`. 세션 루프(`session_watch.watch_network`)가 끊김을 경고 칩(`network`)으로 바로 보이고, `NET_EVENT_MIN_SEC`(10초) 넘게 이어진 끊김만 이벤트·외부 알림(끊김 한 번, 그 끊김의 복구 한 번 - 복구 문구에 복구 시각)으로 남깁니다. 실패 문구의 계좌번호(`CANO`·`ACNT_PRDT_CD`)는 가립니다.
- TR_ID: 호출부가 `data_fetcher.tr_id_for("TTTC…", env_dv)`로 실전/모의를 명시합니다(모의 인증이면 `_url_fetch`도 T→V로 바꿉니다).

### 5-6. 관측 데이터

```mermaid
flowchart LR
    bot["봇 코드"] -- "set_status/add_event/update_stock" --> ST["BOT_STATE"]
    bot -- "logging" --> LB["LOG_BUFFER"]
    bot -- "logging" --> JL["logs/‹env›/bot·errors-날짜.jsonl"]
    ST -- "이벤트 싱크" --> EV["logs/‹env›/events-날짜.jsonl"]
    bot -- "record_tick" --> TK["logs/‹env›/ticks-날짜.jsonl"]
    bot -- "record_shadow (섀도 가상 청산)" --> SH["logs/‹env›/shadow-날짜.jsonl"]
    SH & EV --> SR["shadow_report"] --> API5["/api/shadow · 보고서 '프리셋 가상 비교'·'매수 보류 신호'"]
    bot -- "장 마감: get_daily_fills → write_fills" --> FL["logs/‹env›/fills-날짜.jsonl"]
    FL & EV --> FR["fills_report (FIFO 실제 vs 봇 추정)"] --> API6["보고서 '실제 체결 대조' · 마감 요약 이벤트"]
    ST -- "kill_switch·error·notify=True 이벤트" --> NT["notify (디스코드 웹훅, 전용 스레드)"]
    bot -- "검토 판단" --> RV["review_decisions.jsonl (20MB 순환)"]
    ST --> API["/api/status"]
    LB --> API2["/api/logs"]
    JL & EV --> LA["log_analysis (파일별 증분)"]
    LA --> API3["/api/log-summary · 일일 보고서"]
    TK --> BT["scripts/scalp_backtest.py"]
    RV --> API4["/api/reviews (끝부분만 읽음)"]
```

### 5-8. 뉴스 스탠스

세계 뉴스를 Claude Code 가 사건 단위로 평가해 파일로 남기면, 봇이 그 파일을 읽어 자산배분 비중(15:10)에 반영한다(초단타 매수 수량·방향 반영은 2026-10-29 에 없애고 그날 시세로 엔진이 정하는 시장 스탠스로 바꿨다 - §5-2, MEMORY §3-9). 뉴스 스탠스 기능은 봇에 LLM 키·웹 뉴스 수집 코드를 두지 않는다(시그널 검토기의 KIS 뉴스 제목 조회는 별개). 계약과 이유는 MEMORY §3-9, 설계는 `docs/superpowers/specs/2026-10-22-news-stance-design.md`.

```mermaid
flowchart LR
    CC["Claude Code<br/>/news (직접) · 대시보드 자동 분석 `claude -p` · 예약 작업 평일 09:10 (/news --scheduled)"] -- "웹 검색 → 사건 평가 → 초안" --> CLI["scripts/news_stance.py write<br/>parse_stance 검증, 거부 = 종료 코드 2"]
    CLI -- "원자 저장" --> SF[("config/news_stance.json<br/>모의·실전 공용")]
    CLI --> HIST["logs/news/stance-날짜.jsonl<br/>저장한 버전마다 한 줄"]
    SF --> ST["NewsStanceStore.view(news_enabled)<br/>mtime 캐시 · 상태 판정 · 세기 G"]
    OV[("config/news_override.‹env›.json<br/>오늘 끄기, 계좌별")] --> ST
    ST -- "15:10 rebalance 때 view()" --> AR["AllocRunner.rebalance<br/>G → stance_weights → 목표·주문"]
    ST --> DB["GET /api/news → '뉴스 스탠스' 칸"]
    AR --> LOG["logs/‹env›/alloc-날짜.jsonl 'stance' 줄<br/>(반영 vs 미반영 주문)"]
```

- **상태 판정** (`NewsStanceStore.view(enabled)`): 설정 꺼짐 `disabled` → 오늘 끔 `disabled_today` → 파일 없음 `none` → 읽기·검증 실패 `invalid`(사유) → 작성 뒤 평일 5일 넘게 `stale` → `active`. 호출부는 `active` 일 때만 적용하고 나머지는 중립이다. 꺼진 두 상태에서도 정상 파일이면 `stance`·`alloc` 을 채워(대시보드가 오늘의 스탠스를 보여 주도록) `status` 로만 적용 여부를 가른다. 파일은 (mtime, 크기)가 바뀔 때만 다시 해석하고 실패는 캐시하지 않는다. 세기는 감쇠 때문에 오늘 날짜로 매번 계산하며, 자산배분 G(지속성 가중)를 낸다. 새 버전 이벤트(`poll`)의 세기도 G.
- **자산배분**: `main._run_session_alloc` 이 `stance=lambda: NEWS.view(NEWS_ENABLED)` 를 러너에 넘기고, `AllocRunner.rebalance` 가 **호출 시점에** 읽는다. `news_enabled` 끔이면 소스를 부르지 않고 기본 비중. `active` 면 `stance_weights`(조정 → `check_adjusted` → 실패면 기본 비중 + 오류 이벤트)로 위험자산 비중을 기울이고 위성 비중을 더해 목표 주 수·주문을 만든다(기본 비중으로 낸 주문 `base_orders` 도 함께 계산). `stance` 줄(G·기본/조정 비중·`base_orders`·`orders`·상태·사유)을 `alloc-날짜.jsonl` 에 남기고 이벤트("뉴스 스탠스 반영: … (사건 N건)" `notify=True`, 변화가 없으면 알림 없는 "조정 없음")를 낸 뒤 기존 흐름(상한·dry run·매도 먼저)으로 간다. 스탠스 쪽 예외는 `logger.exception` + 오류 이벤트 후 기본 비중이고, 대체 기록마저 실패하면 `stance` 줄 없이 계속한다. 대상 종목(`universe()`) = 위험자산 + 현금 ETF + (`news_enabled` 일 때만) 위성 4종 - 위성은 보유 중이거나 목표가 있을 때만 호가를 묻고, 0주↔보유 전환은 `rebalance_orders(always=…)` 로 폭 규칙과 무관하게 재조정한다. 조정 비중의 목표는 `_targets(base=(기본 비중, 기본 목표))` 가 늘린 종목을 max(기본 목표, 내림, min(보유, 반올림)) 이하로 줄인다(내림은 새로 사는 것만 막고 이미 가진 주식은 반올림이 지키는 동안 유지). 세션 시작에는 보유 위성 목록을 시스템 이벤트로 한 번 알린다. 세션 `refresh`(세션 시작 알림 전에 한 번 + 루프 매 회)는 `news_enabled` 를 `request_news_enabled` 로 남기기만 하고(이벤트 루프에서 계좌를 읽지 않음), `note_outside_holdings`(세션 시작)·`rebalance`·`check_drawdown`·`end_of_day` 가 계좌를 읽은 직후 `_apply_news_setting` 으로 전환 전후 자산 비율만큼 `AllocState.rebase_peak` 하며 바꾼다(위성 보유가 대상에 들고 나며 생기는 가짜 낙폭 방지, 이벤트 `notify=True`). 고점마다 잰 설정을 `AllocState.peak_news_enabled` 로 저장하고 실행기는 그 값에서 시작하므로, 봇이 멈춘 사이 바꾼 설정도 다음 세션 첫 조회에서 같은 조정을 거친다. 15:10 보기가 `invalid` 면 0.5초 뒤 한 번 더 읽는다.
- **초단타**: 쓰지 않는다(2026-10-29) - 초단타 세션은 뉴스 스탠스를 확인하지도 않는다(`_poll_news` 는 자산배분 세션만). 그날 시세로 정하는 시장 스탠스가 대신한다(§5-2).
- **자동 분석**(2026-11-27): 대시보드 `lifespan` 이 `_news_auto_loop` 를 띄워 `news_auto.CHECK_SEC`(60초)마다 `AUTO.tick(news_auto and news_enabled)` 를 `to_thread` 로 부른다(설정은 매번 컨트롤러에서). `decide` 가 지금 시도할지 정하고(앱 예약 작업이 오늘 스탠스를 이미 썼으면 건너뜀), 시도하면 잠금을 잡고 `claude -p "/news --scheduled"` 자식 프로세스를 파일 출력으로 돌려 끝나면 시작 뒤 스탠스가 저장됐는지로 성공을 가른다. 실패는 중립 + 이벤트·디스코드, 종료 때 `AUTO.stop` 이 자식을 끝낸다. `GET /api/news` 의 `auto` 가 화면 한 줄을 채운다. 계약 MEMORY §3-9.
- **대시보드**: `GET /api/news`(`_news_state` - `NEWS.view` + 오늘 계획의 기본 비중에 같은 `stance_weights` 를 적용한 미리보기 + 화면 라벨), `POST /api/news/override`(`set_override`, 저장 실패 500·성공 이벤트; 끄기는 달력상 오늘만 유효 - `override_today` 가 `day == 오늘` 을 보므로 자정에 풀리고, 15:10 재조정 뒤·저녁·주말에 누르면 다음 재조정 전에 만료된다). 화면은 30초마다 상태 배지만(접혀 있어도), 펼치면 본문을 그린다. KIS 호출 없음.
- **설정** (`BotSettings`, 계좌별): `news_enabled`(켜짐) · `news_tilt_max_pct`(10, 0~20) · `news_sat_each_pct`(5, 0~20, 합계 이하) · `news_sat_max_pct`(10, 0~20). `apply()` 가 `main.NEWS_ENABLED`·`NEWS_LIMITS` 를 갱신해 재시작 없이 다음 확인부터 적용된다. 실전에서 세 한도를 올릴 때 확인 문구 `스탠스 한도 변경`(§5-4).
- **경로**: `config/news_stance.json`(`NEWS_STANCE_PATH`) · `config/news_override.<env>.json`(`NEWS_OVERRIDE_PATH`) · `logs/news/`(`NEWS_LOG_DIR`) - 호출마다 환경변수로 다시 정한다(테스트 conftest 가 임시 경로로).

### 5-9. 오버나잇 다리 (`overnight_enabled`, 초단타 세션 안)

초단타 세션(`run_session`)이 구독 전에 `_overnight_runner` 로 실행기를 만들고(꺼짐·초단타 아님·종목 없음·관심종목과 겹침이면 없음 - 겹침은 상태 파일에 기록된 종목까지) `overnight.run_overnight` 작업을 세션 루프와 따로 띄웁니다. 블로킹 호출은 모두 `asyncio.to_thread`.

```mermaid
flowchart TD
    S[세션 시작] --> M{BUY_TIME 15:12 전?}
    M -- 예 --> SA[sell_all: 확인 못 한 라운드 정산 → 계좌에 없는 기록 지움<br/>→ 설정 종목 ∪ 기록 종목 매도 라운드 RoundTrader]
    SA -- retry/partial --> SA
    M -- 15:12~15:18 --> B[buy: 정지·꺼짐·낙폭·오늘 삼 확인 → 계좌<br/>→ 종목마다 호가·120일선 trend_above → 매수가능 buyable_checked<br/>→ buy_targets → 나눠 사기 라운드]
    B -- retry 60초 --> B
    M -- 15:18 지남 --> L[그날 안 삼]
    SA --> DD[판 몫 손익 → 누적·고점 → 낙폭 한도면 halt]
```

- 정리: `run_session` finally 가 `ovn_runner.stop()` → 구독 해제·폴링 정지·처리 중 틱 대기 → `_stop_overnight`(작업 대기 `INFLIGHT_WAIT_SEC`, 따로 try) 순서. 세션 중 설정 변경은 `_overnight_refresh`(한도·dry run 은 다음 판단부터, 종목은 시작 값, 꺼짐·전략 변경은 `enabled` False → 그날 매수 안 함).
- 오버나잇을 쓰지 않는 세션은 `_overnight_leftover_warning(시작 잔고)` 이 기록된 보유를 알리고(초단타 세션은 계좌에 없는 기록을 지움), 자산배분 세션도 같은 알림만 한다(대상 밖 보유).

## 6. 외부 인터페이스

### 6-1. KIS Open API

| 용도 | 경로 | TR_ID (실전 / 모의) | 호출 위치 |
|---|---|---|---|
| 토큰 발급 | `/oauth2/tokenP` | – | `kis_auth.auth` |
| 호가(틱) | `quotations/inquire-asking-price-exp-ccn` | FHKST01010200 | 폴링 매 초 |
| 현재가 | `quotations/inquire-price` | FHKST01010100 | 후보 시세, 지정가 |
| 일봉 | `quotations/inquire-daily-itemchartprice` | FHKST03010100 | 스윙 RSI·검토 맥락 (5분 캐시) |
| 당일 분봉 | `quotations/inquire-time-itemchartprice` | FHKST03010200 | 엔진 워밍업 |
| 뉴스 / 투자자 | `quotations/news-title` / `inquire-investor` | FHKST01011800 / FHKST01010900 | 검토 맥락 (10분 캐시) |
| 휴장일 | `quotations/chk-holiday` | CTCA0903R (실전 전용) | 하루 1회 |
| 잔고·예수금 | `trading/inquire-balance` | TTTC8434R / VTTC8434R | 킬 스위치·대조·주문 확인 (10초 캐시) |
| 매수 가능 | `trading/inquire-psbl-order` | TTTC8908R / VTTC8908R | 매수 직전 |
| 현금 주문 | `trading/order-cash` | TTTC0802U·0801U / VTTC… (`KIS_NEW_TR_IDS` 계좌면 TTTC0012U·0011U + EXCG_ID_DVSN_CD=KRX·SLL_TYPE·CNDT_PRIC) | 매수·매도 |
| 미체결 / 체결 내역 | `trading/inquire-daily-ccld` (CCLD_DVSN=02 / 01, 연속조회 tr_cont M·F → N) | TTTC8001R / VTTC8001R (`KIS_NEW_TR_IDS` 계좌면 TTTC0081R + EXCG_ID_DVSN_CD=ALL) | 대시보드·킬 스위치·결과 불명 주문 / 장 마감 체결 대조 |
| 취소 | `trading/order-rvsecncl` | TTTC0013U / VTTC0013U | (도구) |

호출 한도: 실전 초당 20건, 모의 초당 5건 → 리미터 간격 0.05초 / 0.5초. 종목당 초당 1회 호가 조회라 **모의투자는 관심종목 3개 이하** 권장.

### 6-2. 그 밖의 외부 서비스

| 서비스 | 용도 | 실패 시 |
|---|---|---|
| KIS 종목 마스터(공개 파일) | 관심종목 후보 코드 대조(개발 시 1회) | 런타임 사용 안 함 |
| 디스코드 웹훅 (`DISCORD_WEBHOOK_URL`, 선택) | 킬 스위치·오류·연결 끊김·장 마감 체결 대조 알림 | 네트워크·5xx 는 30분까지 재시도, 429 는 서버 지정 시간 대기, 그 밖 4xx 는 버리고 경고 (봇은 막지 않음) |

## 7. 저장소(파일)

| 경로 | 내용 | git |
|---|---|---|
| `config/kis_devlp.yaml` | 앱키·시크릿·계좌번호 | 제외 |
| `config/KIS{날짜}-{prod,vps}` | 토큰 캐시 | 제외 |
| `config/bot_settings.{demo,real}.json` | 운영 설정 (원자적 저장) | 제외 |
| `config/bot_positions.{demo,real}.json` | 봇 포지션·결과 불명 주문·그날 킬 스위치 기준·실현손익 (`PositionStore`, 원자적 저장, `BOT_POSITIONS_PATH` 로 이동) | 제외 |
| `config/alloc_state.{demo,real}.json` | 자산배분 고점(+ 잰 뉴스 설정)·정지·마지막 재조정 날짜 (`AllocState`, 원자적 저장, `ALLOC_STATE_PATH` 로 이동) | 제외 |
| `config/overnight_state.{demo,real}.json` | 오버나잇 기록 수량·원가·누적 추정 손익·고점·정지·마지막 매수 날짜 (`OvernightState`, 원자적 저장, 깨진 파일은 덮어쓰지 않음, `OVERNIGHT_STATE_PATH` 로 이동) | 제외 |
| `logs/{demo,real}/overnight-날짜.jsonl` | 오버나잇 매도·매수 계획·주문·dry run 가상 주문·결과(누적·낙폭)·정지·재개·기록 정리 (`overnight_report.overnight_section` 이 보고서 절로) | 제외 |
| `logs/research/scalp-final-test-*` | 초단타 마지막 시험 결과 JSON·실행 기록 `scalp-final-test-runs.jsonl`(시작·결과 줄 - C 판정 실행을 세는 기준이라 지우지 않는다) | 제외 |
| `logs/{demo,real}/alloc-날짜.jsonl` | 자산배분 계획(2026-11-25~ 종가 `close`·120일선 `sma120`)·주문·결과(2026-11-25~ 호가 중간가 `prices`)·dry run 가상 주문·정지·뉴스 `stance` 줄(반영 vs 미반영 주문) (삭제 안 함, `alloc_report.alloc_section` 이 보고서 절로, `backup_data.py` 백업 대상 아님) | 제외 |
| `config/news_stance.json` | 현재 뉴스 스탠스 하나 - 모의·실전 공용 (`scripts/news_stance.py write` 만 쓴다, 원자 저장, `NEWS_STANCE_PATH` 로 이동) | 제외 |
| `config/news_override.{demo,real}.json` | 뉴스 스탠스 '오늘 끄기' 상태 `{day, disabled, at}` - 계좌별, 달력상 오늘(`day`)만 유효해 자정에 무효 (`NEWS_OVERRIDE_PATH`) | 제외 |
| `logs/news/` | `stance-날짜.jsonl`(저장한 스탠스 버전마다 한 줄), `brief-날짜-HHMM.md`(브리핑 원문), `draft-날짜-HHMM.json`(`/news` 초안) - 계좌와 무관, 삭제 안 함·`backup_data.py` 대상 아님(`config/news_stance.json`·`alloc-*.jsonl` 도 마찬가지) (`NEWS_LOG_DIR`) | 제외 |
| `.env` | 실행 환경 | 제외 |
| `logs/{demo,real}/bot·errors-날짜.jsonl` | 운영 로그 (`LOG_RETENTION_DAYS` 30일 뒤 삭제) | 제외 |
| `logs/{demo,real}/events·ticks·shadow-날짜.jsonl` | 이벤트(주문 기록)·틱·섀도 가상 청산 - 삭제 안 함(`DATA_RETENTION_DAYS`), 7일 지난 틱은 세션 시작 때 `.jsonl.gz` (`logfiles.compress_old_files`, 읽기는 `open_text`·`jsonl_files`) | 제외 |
| `logs/{demo,real}/fills-날짜.jsonl` | 장 마감(또는 킬 스위치) 때 받은 그날 실제 체결 내역 + KIS 추정 수수료·세금 (`fills_report.write_fills`, 통째로 다시 씀, 삭제 안 함) | 제외 |
| `logs/{env}/reports/report-날짜.md` | 로그 분석 보고서 (`log_analysis.write_report` - 하루 보고서면 그날 기록이 있을 때 자산배분·오버나잇 절을 끝에 붙임, `day_sections` - 절을 못 만들면 그 자리에 한 줄 안내, 본문은 늘 저장. 세션 종료(`session_end=True` - 체결 조회 뒤)·`analyze_logs.py`·대시보드가 같은 함수로 쓰고, 화면 출력·대시보드 응답은 `write_report_text` 가 돌려준 저장 본문 - 파일을 다시 읽지 않는다, 대시보드는 경로만 줄임) | 제외 |
| `logs/{env}/review_decisions.jsonl` | 검토 판단 기록 (20MB 넘으면 `.1`로 순환) | 제외 |

## 8. 안전장치 계층

자산배분(alloc) 주문은 아래 표가 아니라 `AllocRunner` 의 장치를 거칩니다: 데이터 검사(마지막 봉 날짜·7일·±25%) → 목표 비중 검사(`check_weights`) → 호가 없음·스프레드 0.5% 초과 종목 건너뜀 → 1회 주문 상한(`alloc_max_order_amount`, 주문 호가로 계획 때·주문 직전 두 번, 매도는 나눠 같은 날 - rotation 은 매수도 상한 이하로 나눠 같은 날(`split_buys`)이고 1주가 상한보다 비싼 종목은 사지 않음) → 총 매매 한도(예산 %) → 매수가능금액 → 실행기 `halt_buys` → 결과 불명 주문 확정 전 재주문 금지. 계좌 단위로는 낙폭 한도(`check_drawdown`, 10분 - 계좌 조회 실패면 1분 뒤 다시)와 수동 '전량매도'. 뉴스 스탠스는 이 장치들 **위에** 얹힌 조정일 뿐이다: 기존 종목은 기본 비중에서 ±`news_tilt_max_pct`%p, 위성은 종목당 `news_sat_each_pct`%·합계 `news_sat_max_pct`% 이내(`check_adjusted` 가 어기면 그날은 기본 비중으로), 위의 예산·상한·낙폭 한도·dry run 은 그대로 적용된다. 실전 설정 변경은 '자산배분 전환'·'순환 전환'(`alloc_signal` 을 rotation 으로 바꿀 때만)·'예산 변경'(최대치 `ALLOC_MAX_BUDGET`)·'상한 변경'(≤ `MAX_ORDER_AMOUNT`)·'스탠스 한도 변경'(뉴스 한도 인상).

초단타·스윙 주문 한 건이 나가기까지 거치는 순서입니다. 위에서 막히면 아래로 가지 않습니다.

| # | 장치 | 위치 | 비고 |
|---|---|---|---|
| 1 | 킬 스위치 (계좌 손실률) | `KillSwitch.check` → `on_tick` 첫 단계 | 발동 후 모든 매수 거부 (`halt_buys`) |
| 2 | 엔진 한도 | `ScalpEngine` | 하루 거래 수, 청산 후 대기, 연속 손실 중지, `no_entry_after`(기본 15:10) 이후 신규 금지, 스프레드 상한, 1단계 하락 국면, 시장 스탠스(켬일 때: 급락이면 신규·추가 매수 중지, 약세면 신규 진입 금액 ×0.75 최소 1주 - 엔진 단계라 아래 확인·KIS 호출 없이 막힘) |
| 2-1 | 하루 손실 한도 | `_daily_loss_hit` (`_scalp_buy_block` 첫 단계) | 설정 `daily_loss_limit`(원, 0=끔). 모든 종목 엔진의 오늘 실현손익 합 ≤ −한도면 그날 신규·추가 매수 거부, 매도는 계속 |
| 3 | 짝 종목 동시 보유 금지 | `_paired_exposure` + 짝 계좌 보유 확인 | 정방향 ↔ 인버스 |
| 4 | 1회 주문 상한 | `cap_order_qty` (매도1 호가 기준) | 실전 기본 10만원, 0 불가, 인상 시 "상한 변경", 최대치 `.env` |
| 5 | 시장 국면 검토 | `_regime_ok` (5분 캐시) | 검토기 거부권. 일봉 조회 실패는 거절로 캐시하지 않고 '국면 검토 보류 - 일봉 조회 실패' 30초 |
| 6 | 종목 비중 한도 | `_exceeds_position_limit` | 총평가금액 조회 실패면 매수 안 함 |
| 7 | 매수 가능 수량 | `get_buyable_amount` | |
| 8 | 주문 전 잔고 확인 | `fresh_holding_quantity` | 실패면 매수 보류 (결과 확인 기준값) |
| 9 | 킬 스위치 재확인 | `_execute_scalp` | 확인 도중 다른 종목에서 발동한 경우 |
| 10 | 실행기 매수 차단 | `OrderExecutor.halt_buys` | 마지막 방어선 |

주문 뒤: 응답 없음이면 확정될 때까지 그 종목을 묶고 잔고·미체결로 체결 확인(다시 사거나 팔지 않음), 확정 거부만 간격을 두고 재시도, 30초마다 잔고와 **하향만** 대조(조회 실패는 무시, 2회 연속 확인, 줄어든 수량은 손익 기록). 세션 종료 때 남은 포지션·결과 불명 주문은 오류 이벤트·경고 칩(`BOT_STATE.set_alert`)으로 알리고 저장해 다음 세션에서 이어서 관리.

대시보드: 실전 시작은 "실전 시작", 수동 킬 스위치는 "전량매도" 확인 문구. 요청 보호(`request_guard` = `_blocked` → 라우트 → `_secure`)는 순서대로 Host 허용 목록(DNS 리바인딩) → 루프백이 아닌 접속은 `DASHBOARD_TOKEN` 필수 → 실전 API 문서 404 → `/api/*` 는 화면 헤더 `X-Dashboard-Client`(다른 사이트의 단순 요청이 KIS 조회를 쏟지 못하게, `/api/health`·문서 제외) → 변경 요청의 Origin 검사(CSRF), 그리고 라우트의 선택적 `DASHBOARD_TOKEN`(`require_token`, 바이트 비교). 모든 응답에 nosniff·`X-Frame-Options: DENY`·CSP(`default-src 'self'`, 반대편 대시보드 연결 허용, `frame-ancestors 'none'`), CORS 는 `/api/health` 만 반대편 대시보드 출처에. 응답의 이 PC 경로는 `_public_text` 로 줄입니다.

## 9. 설정 모델

| 층 | 저장 | 바꾸는 곳 | 반영 |
|---|---|---|---|
| 실행 환경 | `.env` | 편집기 | 프로세스 시작 시 (`envutil`로 읽음, 잘못된 값은 기본값) |
| KIS 계정 | `config/kis_devlp.yaml` | 편집기 | `kis_auth` import 시 |
| 운영 설정 | `config/bot_settings.<env>.json` | 대시보드 ⚙ 설정 | `apply()` 즉시. 관심종목·전략·검토기는 재시작 후 |
| 프리셋 | 코드(`runtime/presets.py`) | 설정 창 버튼 | 폼에 채움 → 저장 시 |

`BotSettings` 필드 → `ScalpParams` 필드 매핑은 `SCALP_FIELD_MAP` 한 곳입니다. 필드를 추가하면 `dashboard/schemas.SettingsModel`, `index.html` 입력, `app.js` 필드 목록(FLOAT/INT/STR/BOOL)을 함께 고칩니다(§12).

## 10. 관측성: 상태·로그·분석

- **`BOT_STATE`**: 상태(`running`·`waiting_market`·`kill_switch`·`error` 등), 종목별 행(가격·포지션·대기 사유·최근 틱·조회 ms), 이벤트(주문·검토·킬 스위치·시스템), 자산 추이, 킬 스위치 수치. 대시보드 `/api/status`가 2초마다 읽습니다. 화면은 처음에 최신 이벤트 80건·자산 추이 400점(줄임)을 받고, 이후 `?events_after=<seq>&equity_after=<ms>` 로 새것만 받아 쌓는다(거르는 일은 `BOT_STATE.snapshot(events_after, equity_after, events_limit)` 이 잠금 안에서). `bot.event_seq` 가 줄거나 `started_at`·`instance_id`(대시보드 서버 실행마다 새 값)가 바뀌면 초기화로 보고 전체를 다시 받는다. 화면의 '오늘' 값(실현손익·거래 수·하락 국면)은 오늘 시세가 들어온 종목 행만 쓴다 - 종목 행은 틱이 올 때만 갱신돼 장 전·정지 중에는 어제 값이 남아 있기 때문. 접힌 분석 칸(가상 비교·오류 요약·검토 판단)은 펼쳤을 때만 조회(오류 요약 건수 배지만 5분마다).
- **로그 파일**: `bot`(INFO 이상), `errors`(WARNING 이상, 스택 포함), `events`(BOT_STATE 이벤트). 처리되지 않은 예외(메인·스레드·asyncio)도 `errors`에 남습니다.
- **분석**: `log_analysis.analyze`가 오류를 지문(숫자·따옴표 값 정규화)으로 묶고, KIS 엔드포인트별 실패(초당 초과·재시도 소진·요청 실패·HTTP)를 집계해 조치를 제안합니다. 마지막 "KIS HTTP" 줄의 본문에 EGW002xx 가 있으면 HTTP 오류가 아니라 재시도 소진으로 셉니다. 끊김 요약 줄의 `×N` 은 N건으로 세고, 요청 실패의 절반 이상이 PC 쪽 원인(dns·refused·connect_timeout)이면 PC 네트워크·절전 확인을 제안합니다. **로그 문구 계약**: `kis_auth._url_fetch`·`_NetState`의 "KIS 요청 실패 <경로> | <예외> [×N] (<원인>…", "KIS HTTP", "EGW002xx" 문구를 바꾸면 정규식도 바꿔야 합니다.
- **시세 수집 상태**: 보고서(`analyze(shadow=True)` 또는 `feed=True`, `analyze_logs.py --json`)에만 `log_analysis.feed_summary` 가 `ticks-날짜.jsonl(.gz)`·`errors-날짜.jsonl` 을 한 줄씩 읽어 종목별 틱 간격 중앙값(0.01초 칸 히스토그램)·3초 이상 공백·최장 공백, 호가 조회(`inquire-asking-price-exp-ccn`) EGW00201 거부율(재시도 경고 ÷ (성공 틱 + 경고), 시간대별 - 틱이 없으면 내지 않고 건수만), 전체 종목이 30초 넘게 멈춘 구간(끊김 후보)을 낸다. 600초 넘는 간격은 그사이 그날 events 에 세션 시작·종료가 있을 때만 세션 밖으로 뺀다(봇이 돌던 중의 긴 끊김은 공백·끊김 후보로 세고, 그날 events 가 없으면 모두 뺀다). 대시보드 30초 폴링 요약은 틱 파일을 읽지 않는다. 재시도 경고 문구 "KIS 초당 호출 초과(EGW00201) <경로> - Ns 후 재시도" 도 로그 문구 계약에 든다.

### 10-1. 섀도(가상) 매매

`SignalClient._on_tick_scalp` 는 실제 주문 처리 **뒤에**(finally) 같은 틱을 `ShadowBook.on_tick` 에 넣습니다. 변형은
`presets.shadow_variants(SCALP_PARAMS)` = 현재 설정(`current`) + 폭 방식만 바꾼 현재 설정(`current_vol` 또는 `current_fixed`) + 1단계 국면만 바꾼 현재 설정(`current_noregime` 또는 `current_regime`) + 돌파 진입 필터만 바꾼 현재 설정(`current_nofilter` 또는 `current_filter`, momentum 일 때만 - '켬' 값은 `BotSettings()` 기본값) + 시장 스탠스만 바꾼 현재 설정(`current_nostance` 또는 `current_stance`) + 프리셋 6종이며, 주문 금액 등은 운영 설정 그대로입니다.
`SCALP_PARAMS` 객체가 바뀌면(설정 저장) 파라미터만 교체하고 가상 포지션은 유지합니다. 가상 결정은 `simulate_fill`(재생 백테스트와
같은 규칙: 매수 매도1·매도 매수1, 실패 없음)로 즉시 체결하고, 청산마다 `record_shadow` 가 shadow 파일에 한 줄 씁니다.
워밍업 분봉·시가·전일 종가는 가상 엔진에도 같이 넣고(`ShadowBook.set_day_open`·`set_prev_close` - 장중에 새로 생긴 변형도 받은 값으로), 시장 스탠스는 실제 엔진에 넣은 값을 모든 변형에 같이 넘기며(`on_tick(market_stance=)`), 세션 정리 때 남은 가상 포지션은 마지막 틱으로 "세션 종료" 청산합니다. 시장 스탠스는 엔진 단계 막힘이라 보고서 '매수 보류 신호' 절이 아니라 섀도 `current_stance`/`current_nostance` 비교로 효과를 봅니다.

- 계좌 단위 장치(짝·상한·매수 가능·국면 검토·킬 스위치·하루 손실 한도)는 가상 매매에 적용하지 않습니다 → '현재 설정(가상)' vs '실제 체결' 차이가 체결·안전장치 영향.
- 예외는 종목별로 한 번만 로그하고 삼킵니다(실제 매매에 영향 없음). 비용은 종목당 틱마다 약 0.05ms(10개 엔진).
- 설정 `shadow_presets`(기본 켬)로 끕니다. KIS 호출은 없습니다.

## 11. 테스트 구조

- `pytest.ini` → `tests/`만 수집, 네트워크 불필요. `tests/conftest.py`가 **가짜 `kis_auth`** 를 `sys.modules`에 먼저 등록합니다(실제 import는 토큰 파일·알림톡 부작용).
- 공용 픽스처: `fake_ka`(응답기 주입), `client`(대시보드 TestClient, 임시 설정), `real_ka`(임시 설정 폴더로 실제 `kis_auth` 로드), `HttpResp`, 자동 적용 `_isolated_env`(포트·검토기·상한 환경변수 제거), 로그 폴더 임시화.

커버리지: `pytest --cov` (`.coveragerc`, 브랜치 기준) 99.9% - 남은 몇 곳은 도달 불가 분기(이미 앞에서 걸러진 조건)입니다.

| 파일 | 다루는 것 |
|---|---|
| `test_integration_session.py` | **통합**: 실제 `run_session`(폴링 매니저·SignalClient·킬 스위치·엔진·실행기·틱 기록·일일 보고서)을 가짜 브로커로 - 돌파 매수→익절, 짝 차단, 킬 스위치 청산, 정지 시 잔여 포지션 경고, 서비스 모드 |
| `test_main_full.py`, `test_engine_edges.py`, `test_runtime_full.py` | main·엔진·런타임 경계값 (장 시간 경계, 상한 0·가격 0, 날짜 넘김, 설정 범위 양 끝, 로그 분석 규칙별 제안 등) |
| `test_kis_auth_full.py` | 실제 kis_auth(임시 설정): 토큰 저장·재사용·만료·잠금·재발급 폭주, 재시도·백오프, 디버그 마스킹, 웹소켓 샘플(가짜 연결) |
| `test_data_fetcher_full.py`, `test_trading_core.py` | 모든 KIS 조회의 성공·실패·미인증·쉼표 숫자·캐시 세대·단일 조회, 실행기·잔고·폴링 매니저 |
| `test_indicators_full.py`, `test_candlestick_full.py` | 지표 91종 공통 계약(빈 입력·기간 경계·평탄·NaN·값 범위)·참조 구현 비교, 캔들 66종 성립·경계·중립 |
| `test_scripts_cli.py`, `test_dashboard_controller.py` | 스크립트 CLI 전체 옵션·오류, 대시보드 진입점, 컨트롤러 수명주기, 운영자 흐름(설정→시작→정지→보고서) |
| `test_main.py`, `test_safety_fixes.py` | 킬 스위치, 주문 경로 안전장치, 대조, 타임아웃 주문 확인, KIS 계층 재시도·토큰 |
| `test_scalper.py`, `test_pyramiding.py`, `test_pairs.py` | 엔진 진입·청산·호가 칸 하한·추세 보유·추가매수·짝 종목 |
| `test_market_stance.py`, `test_scalper_stance.py`, `test_main_stance.py` | 시장 스탠스: 등급 경계·히스테리시스 전이표·부동소수 꼬리·잘못된 입력(순수 로직), 엔진 전일 종가 보존·09:00 전 미계산·꺼짐 무영향·배율·최소 1주·급락 막힘(청산 무관)·추가매수 배율 없음, main 주입(기준 종목 포함·인버스 제외)·급락이면 계좌 확인 전 막힘·상한이 늘린 수량을 자름·등급 바뀜 이벤트·전일 종가 재시도·설정 기본 꺼짐 |
| `test_shadow.py` | MFE/MAE, 공용 가상 체결, `ShadowBook`, 섀도 집계·보고서·`/api/shadow`, 틱 연동(예외 격리·설정 변경), 하루 손실 한도 |
| `test_review_fixes.py` | 2026-10-11 코드 리뷰 재현: 장중 시작 시가 유지, 잘린 틱 창, 섀도 변형별 시장 국면·새 변형 준비, 재생 시가·워밍업·지정가, 세션 전략·킬 스위치 행, 설정 오류 필드, 자산 추이 시각, 수정주가 병합 |
| `test_dashboard.py`, `test_profiles.py`, `test_presets.py`, `test_universe.py` | API, 실전 안전장치, 프로필, 프리셋, 후보 목록, 시장 스탠스 체크박스·경고 칩(`tests/js/stance_alert_check.js`, node) |
| `test_news_schema.py`, `test_news_strength.py`, `test_news_tilt.py` | 뉴스 스탠스 순수 로직: 검증 규칙 각각·`assessed_for`(형식), 등급 → 세기·감쇠 표·오래된 파일·요인 세기(세기), 변환표 고정·`adjust_weights`·`check_adjusted`·`stance_weights`(조정). 공용 초안 `tests/news_samples.py` |
| `test_news_store.py`, `test_news_script.py` | 파일 계층(mtime 캐시·상태 6가지·이벤트 한 번·끄기 상태·원자 저장·이력)과 CLI(`write` 거부 메시지·종료 코드, `show` 출력, `when` 시각 경계) |
| `test_main_news.py`, `test_settings_news.py` | main 연결(`_poll_news` 60초·예외 중립, 초단타는 뉴스 스탠스를 쓰지 않음 - 강한 비관 스탠스에도 수량·막힘 불변, 초단타·스윙 세션은 확인하지 않음)과 설정 4개(기본·범위·`apply`) |
| `test_dashboard_news.py` | `GET /api/news` 상태별·`POST /api/news/override`·실전 `스탠스 한도 변경` 확인·SettingsModel 기본값 일치·화면 마크업. `tests/js/news_panel_check.js`(node)를 불러 칸 렌더·이스케이프를 가짜 DOM 으로 확인(node 가 없으면 건너뜀) |
| `test_feed_health.py` | 시세 수집 상태: 합성 틱·오류 파일로 간격·공백·세션 밖 제외(세션 시작·종료 기록)·뒤섞인 줄·.gz·거부율·끊김 후보·조치 제안·보고서 절 |
| `test_logging.py`, `test_hardening.py` | 로그 파일·분석, 예외 처리·환경변수·캐시·세션 재시도 |
| `test_data_fetcher.py`, `test_order_executor.py`, `test_warmup_and_polling.py`, `test_websocket_manager.py` | KIS 조회·주문 파라미터, 워밍업, 폴링 주기 |
| `test_indicators.py`, `test_candlestick.py`, `test_review.py`, `test_signal_and_risk.py` | 지표·패턴, 검토기, Signal |

## 12. 확장 가이드

**새 운영 설정 필드 추가**
1. `BotSettings`에 필드·기본값, `validate()`에 범위 검사. main 전역으로 쓰는 값이면 `apply()` 와 main 전역 기본값·conftest `_restore_main_settings` 목록에도(예: `NEWS_ENABLED`·`NEWS_LIMITS`), 실전에서 올릴 때 확인 문구가 필요한 값이면 `dashboard/app.py` `_guarded_changes` 에도(§5-4).
2. 초단타 파라미터면 `ScalpParams` 필드 + `SCALP_FIELD_MAP`.
3. `dashboard/schemas.SettingsModel` 필드 (extra=forbid라 빠지면 422).
4. `index.html` 입력 + `app.js`의 `FLOAT_FIELDS`/`INT_FIELDS`/`STR_FIELDS`/`BOOL_FIELDS`.
5. 전략 파라미터면 `PRESET_FIELDS`와 **모든** 프리셋에 값 추가(테스트가 강제).
6. `docs/USER_GUIDE.md` 설정 표, `MEMORY.md` 변경 이력.

**새 진입·청산 규칙** — `ScalpEngine`에만 넣습니다(실시간·재생 공용). 결정은 `pending`을 세우고 반환, 결과는 `confirm_*`/`order_failed`로 받습니다. 쌓인 틱으로 `scripts/scalp_backtest.py --grid`/`--compare-presets` 비교 후 기본값을 정합니다.

**새 KIS 조회** — `data_fetcher`에 추가: `_assert_trenv_ready` → `ka._url_fetch` → `_to_int/_to_float` 변환 → 실패 시 빈 DataFrame/dict (실패와 "없음"을 구분해야 하면 `None` 반환 변형을 따로). TR_ID는 `tr_id_for`, 계좌는 `account_params`.

**새 대시보드 API** — `dashboard/app.py`에 `dependencies=[Depends(require_token)]`, 블로킹 호출은 `asyncio.to_thread`, 예상 가능한 실패는 `HTTPException`(503 등)으로. 응답 모델은 `schemas.py`.
