<div align="center">

# 📈 kis-quant-bot

**한국투자증권 Open API 국내 ETF 자동매매 시스템**

자동매매 봇 · 관리 대시보드 · 백테스트·연구 도구

[![CI](https://github.com/48harry/kis-quant-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/48harry/kis-quant-bot/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![pandas](https://img.shields.io/badge/pandas-150458?logo=pandas&logoColor=white)
![pytest](https://img.shields.io/badge/pytest-0A9EDC?logo=pytest&logoColor=white)
![coverage](https://img.shields.io/badge/coverage-99.9%25-brightgreen)
![Claude Code](https://img.shields.io/badge/Claude_Code-D97757?logo=claude&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-blue)

</div>

한국투자증권(KIS) Open API 로 국내 ETF 를 자동매매하는 봇과, 이를 실행·감시하는 웹 대시보드입니다. 모의투자·실전 계좌를 각각 별도 프로세스로 운영합니다.

| 📊 매매 전략 | 🛡️ 안전장치 | 🧰 운영·분석 도구 |
|:---|:---|:---|
| 자산배분(추세·모멘텀 순환), 뉴스 기반 비중 조정, 초단타 엔진 | 주문 상한 이중 검사, 킬 스위치, 낙폭 정지, 결과 불명 주문 처리, 재시작 복구 | 대시보드, 일일 로그 보고서, 체결 대조, 디스코드 알림, 틱 재생 백테스트 |

> [!WARNING]
> **투자 권유가 아닙니다.** 이 코드는 수익을 보장하지 않으며, 실전 계좌로 실행하면 실제 주문이 나갑니다. 사용에 따른 결과는 사용자 책임입니다. 반드시 모의투자로 먼저 확인하세요.

<details>
<summary><b>목차</b></summary>

- [아키텍처](#-아키텍처)
- [매매 전략](#-매매-전략)
- [안전장치](#-안전장치)
- [운영 도구](#-운영-도구)
- [백테스트·연구 도구](#-백테스트연구-도구)
- [기술 스택](#-기술-스택)
- [품질](#-품질)
- [빠른 시작](#-빠른-시작)
- [저장소 구성](#-저장소-구성)

</details>

## 🏗 아키텍처

```mermaid
flowchart TB
    U["🖥️ 브라우저<br/>대시보드"] <-->|HTTP| API

    subgraph P["대시보드 프로세스 (계좌당 1개)"]
        API["FastAPI<br/>BotController"] --> LOOP["run_bot<br/>세션 루프"]
        LOOP --> STRAT["전략<br/>자산배분 · 초단타"]
        STRAT --> SAFE["안전장치<br/>주문 상한 · 킬 스위치 · 낙폭 정지"]
        SAFE --> EXEC["주문 실행기"]
        EXEC --> GATE["kis_auth 관문<br/>레이트 리밋 · 재시도 · 토큰"]
        LOOP --> LOG["jsonl 로그"]
        LOG --> REP["일일 보고서 · 디스코드 알림"]
    end

    GATE <-->|REST| KIS[("KIS Open API<br/>시세 · 잔고 · 주문")]
    NEWS["Claude Code<br/>/news"] -->|"등급만 (검증된 JSON)"| STANCE["news_stance.json"]
    STANCE -.->|"비중 ±몇 %p"| STRAT
```

- 계좌(모의·실전)마다 대시보드 프로세스를 하나씩 띄우고, 봇은 그 안의 서버 루프에서 돕니다.
- 봇은 상태를 `BOT_STATE` 에 쓰고, 대시보드는 읽기만 합니다.
- 모든 KIS 호출은 `kis_auth._url_fetch` 한 곳을 지납니다.

## 📊 매매 전략

대시보드 설정에서 계좌별로 전략을 고릅니다.

| 전략 | 동작 |
|---|---|
| **자산배분** (`alloc`) | 신호 세 가지 중 하나로 목표 비중을 정합니다: 120일 이동평균 추세(`ma120`), 복합 점수(`composite`), 모멘텀 순환(`rotation`, 상위 2종·월말 결정). 하루 한 번 15:10 에 재조정하며 매도를 먼저 냅니다. 주문은 상대 호가 지정가로 내고, 30초 안에 체결되지 않으면 취소 후 최대 3번 다시 냅니다 |
| **뉴스 스탠스** (자산배분 보조) | Claude Code `/news` 가 세계 뉴스를 사건 단위로 평가해 등급만 기록합니다. 코드의 변환표가 등급을 비중 조정(± 몇 %p)과 위성 ETF(금·원유·방산 등) 비중으로 바꿉니다. 조정 폭은 설정의 한도 3개로 묶입니다 |
| **초단타** (`scalp`) | 종목당 1초 주기로 호가를 폴링해 N초 고가 돌파(momentum) 또는 평균 되돌림(reversion)으로 진입합니다. 익절·손절, 트레일링, 보유 시간, 추가매수, 정방향·인버스 ETF 짝 매매, 기준 종목 등락률에 따른 시장 스탠스를 지원합니다. 설정 프리셋 6종이 있습니다 |
| **오버나잇** (초단타 세션 안, 기본 꺼짐) | 15:12~15:18 에 ETF 를 사서 다음 날 아침에 팝니다. 120일선 필터와 낙폭 정지를 둡니다 |
| **스윙 RSI** (`swing_rsi`) | 일봉 RSI 과매도 신호 → 매수 한도 → 시그널 검토기 → 1주 매수 (청산은 하지 않는 단순 예제 전략) |

## 🛡 안전장치

| 상황 | 동작 |
|---|---|
| **응답이 끊겨 주문 결과를 모를 때** | 다시 보내지 않습니다. 주문을 '결과 불명'으로 묶고, 잔고·미체결 조회로 확정할 때까지 그 종목의 다음 결정을 막습니다 |
| **조회 실패** | 실패를 '0주'로 취급하지 않습니다. 조회 함수는 실패(`None`)와 '없음'을 구분하고, 대조는 줄이는 방향으로만 합니다 |
| **큰 주문** | 1회 주문 상한을 **설정 저장 때와 주문 직전에 두 번** 검사합니다. 올리려면 확인 문구를 입력해야 하고, 실전 최대치는 `.env` 가 정합니다 |
| **급락** | 킬 스위치는 미체결 취소 → 전량 매도 → 매수 차단 순으로 움직입니다. 자산배분은 낙폭 한도에서 정지하고, 대시보드에서 '재개'를 눌러야 다시 투자합니다 |
| **프로세스 재시작** | 봇 포지션을 파일에 남기고, 세션 시작 때 계좌와 대조해 되돌립니다. 봇 기록 밖의 보유는 건드리지 않습니다 |
| **AI 판단 실패** | 뉴스 스탠스는 어떤 실패든 '스탠스 없음'으로 돌아가 주문 경로를 막지 않습니다(fail-open). 시그널 검토기는 실패하면 거절합니다(fail-closed) |
| **KIS API 제약** | 한 관문에서 레이트 리밋·재시도·타임아웃·토큰 재발급을 처리합니다 |
| **PC 절전·네트워크 끊김** | 세션 동안 Windows 대기를 막고, 끊김·복구를 감지하고, 놓친 재조정을 안내합니다. 전날 계획을 다음 날로 잇지 않습니다 |
| **실전 실행** | 실전 시작·상한 변경·전량 매도는 확인 문구를 입력해야 하고, 실전 계좌는 자동 시작하지 않습니다 |

## 🧰 운영 도구

- **📊 대시보드** — 모의·실전을 별도 프로세스로 띄웁니다. 시작·정지, 설정, 자산 추이, 포지션, 이벤트·오류 요약, 경고 칩(연결 끊김·남은 포지션 등)을 보여 줍니다. 루프백·허용 Host·전용 헤더가 아닌 요청은 막습니다.
- **📝 로그 분석** — 모든 이벤트를 jsonl 로 남기고 매일 보고서를 만듭니다. 오류 유형별 발생 위치, KIS 실패 원인, 자산배분 재조정 결과, 섀도 매매 비교가 들어갑니다.
- **🧾 체결 대조** — 장 마감 때 KIS 실제 체결 내역을 받아 봇이 추정한 손익과 비교합니다.
- **🔔 디스코드 알림** — 킬 스위치·오류·연결 끊김·장 마감 요약.
- **🤖 뉴스 자동 분석** — 대시보드가 평일 장중에 `claude -p "/news --scheduled"` 를 실행해 뉴스 스탠스를 갱신합니다(설정에서 켜고 끔). 저장 전에 봇과 같은 검증을 거칩니다.

## 🔬 백테스트·연구 도구

- **틱 재생 백테스트** ([`scalp_backtest.py`](scripts/scalp_backtest.py)) — 기록한 틱이나 1분봉을 실시간과 같은 엔진으로 재생합니다. 초단타 엔진은 주문하지 않고 결정만 돌려주는 순수 로직이라 실시간 루프와 재생이 같은 코드를 씁니다. 프리셋 비교, 파라미터 그리드, 여러 종목 동시 재생을 지원합니다.
- **사전 등록 연구 스크립트** ([`research_intraday.py`](scripts/research_intraday.py), [`research_swing.py`](scripts/research_swing.py), [`research_overnight.py`](scripts/research_overnight.py)) — 규칙을 스펙 문서로 먼저 고정한 뒤 검정합니다. 결과에 스펙의 SHA-256·HEAD 커밋·라이브러리 버전을 기록하고, 판정 실행 기록이 있으면 `--rerun` 없이 다시 돌기를 거부합니다.
- **시그널 검토기 리플레이** ([`review_backtest.py`](scripts/review_backtest.py)) — 과거 일봉으로 검토기의 승인·거절을 재현합니다.

## 🧱 기술 스택

| 영역 | 사용 기술 |
|---|---|
| 언어·런타임 | Python 3.11+, asyncio (블로킹 KIS 호출은 `to_thread`, 공유 상태는 `threading.Lock`) |
| 백엔드 | FastAPI, Pydantic v2, requests (연결 재사용 세션) |
| 데이터·분석 | pandas 2.x, numpy 2.x (지표는 Wilder 평활, 통계 검정·부트스트랩) |
| 프런트엔드 | 프레임워크 없는 단일 페이지 HTML/JS, HTTP 폴링 |
| 외부 연동 | 한국투자증권 Open API, Claude Code (`claude -p`), 디스코드 웹후크 |
| 품질 | pytest, pytest-cov (브랜치 커버리지), ruff (린트·docstring·타입 힌트) |
| 운영 | Windows (대기 방지 `SetThreadExecutionState`, PowerShell 자동 시작) |

## ✅ 품질

| 항목 | 내용 |
|---|---|
| 테스트 | 약 30,000줄 (본 코드 약 29,000줄). 네트워크 없이 가짜 `kis_auth` 로 실행 |
| 커버리지 | **99.9%** (브랜치 포함) |
| 정적 검사 | `ruff` 린트(E9·F·B), `mypy --strict`(일부 모듈은 단계적 적용), 모든 함수에 한국어 docstring·타입 힌트 |
| CI | GitHub Actions 에서 푸시·PR 마다 리눅스·윈도우로 테스트(커버리지 99% 미만이면 실패)·ruff·mypy 실행 |
| 알려진 버그 | 바로 못 고치면 `xfail(strict=True)` 로 남깁니다. 고치면 테스트가 표시를 지우라고 알려 줍니다 |

## 🚀 빠른 시작

> Python 3.11 이상, Windows 기준입니다. 앱키는 [KIS Developers](https://apiportal.koreainvestment.com)에서 발급합니다.

```bash
pip install -r requirements.txt -c constraints.txt
copy config\kis_devlp.example.yaml config\kis_devlp.yaml   # 앱키·계좌번호 (git 제외)
copy .env.example .env

python -m dashboard --env demo      # 모의투자 → http://127.0.0.1:8100
pytest                              # 테스트 (KIS 호출 없음)
```

📘 설치·운영·문제 해결은 [사용 설명서](docs/USER_GUIDE.md), 모듈 구조와 데이터 흐름은 [아키텍처 문서](docs/Architecture.md), 기능별 설계는 [스펙 문서](docs/superpowers/specs/)에 있습니다.

## 📁 저장소 구성

<details>
<summary>펼쳐 보기</summary>

| 경로 | 내용 |
|---|---|
| `main.py` | 봇 오케스트레이션: 종목별 틱 처리·주문, 킬 스위치, 세션 루프 |
| `kis_auth.py` | KIS 인증·토큰 캐시, 모든 REST 호출의 관문 |
| `strategy_builder/core/` | 조회·주문 실행·잔고·호가 폴링·호가 단위·지표 |
| `strategy_builder/strategies/` | 자산배분, 뉴스 스탠스 변환, 초단타 엔진, 시장 스탠스, 섀도 매매 |
| `strategy_builder/runtime/` | 자산배분 실행기, 오버나잇, 설정·프리셋, 봇 상태, 로그 분석, 체결 대조, 알림 |
| `strategy_builder/review/` | 시그널 검토기 |
| `dashboard/` | 관리 대시보드 (FastAPI + `static/`) |
| `scripts/` | 틱 재생 백테스트, 연구 스크립트, 로그 보고서, 체결 채우기, 뉴스 스탠스 CLI |
| `docs/` | 사용 설명서, 아키텍처, 기능별 설계 스펙 |
| `tests/` | pytest 테스트 (공용 픽스처는 `conftest.py`) |

</details>

> [!NOTE]
> 코드 주석의 `research-log §…`·`MEMORY §…` 는 이 저장소에 포함하지 않은 내부 기록을 가리킵니다.
> KIS 공식 샘플 코드는 포함하지 않았습니다. 원본은 [koreainvestment/open-trading-api](https://github.com/koreainvestment/open-trading-api)에 있습니다.

## 📄 라이선스

[MIT](LICENSE)
