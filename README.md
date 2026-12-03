<div align="center">

# 📈 kis-quant-bot

**한국투자증권 Open API 국내 ETF 자동매매 시스템**

자산배분 봇 · 관리 대시보드 · 사전 등록 전략 검증

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![pandas](https://img.shields.io/badge/pandas-150458?logo=pandas&logoColor=white)
![pytest](https://img.shields.io/badge/pytest-0A9EDC?logo=pytest&logoColor=white)
![coverage](https://img.shields.io/badge/coverage-99.9%25-brightgreen)
![Claude Code](https://img.shields.io/badge/Claude_Code-D97757?logo=claude&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-blue)

</div>

2026년 8월에 시작해 모의·실전 계좌(소액)에서 매일 돌리며 키워 온 개인 프로젝트입니다.
수익률보다 **실계좌에서 사고가 나지 않는 시스템**과 **스스로를 속이지 않는 검증**에 공을 들였습니다.

| 🛡️ 안전한 실행 계층 | 🔬 정직한 전략 검증 | 🤖 제한된 AI 활용 |
|:---|:---|:---|
| 주문 상한 이중 검사, 킬 스위치, 결과 불명 주문 처리, 재시작 복구 | 사전 등록 → 판정 1회 → 재실행 거부, 섀도 매매로 비교 | AI 는 거부권·등급 판단만. 수량·한도는 코드가 정한다 |

> [!WARNING]
> **투자 권유가 아닙니다.** 이 코드는 수익을 보장하지 않으며, 실전 계좌로 실행하면 실제 주문이 나갑니다. 사용에 따른 결과는 사용자 책임입니다. 반드시 모의투자로 먼저 확인하세요.

<details>
<summary><b>목차</b></summary>

- [아키텍처](#-아키텍처)
- [전략 이력](#-전략-이력)
- [초단타를 접은 과정](#-초단타를-접은-과정-사전-등록-판정)
- [실행 계층의 설계 결정](#-실행-계층의-설계-결정)
- [운영 도구](#-운영-도구)
- [기술 스택](#-기술-스택)
- [품질](#-품질)
- [빠른 시작](#-빠른-시작)
- [저장소 구성](#-저장소-구성)

</details>

## 🏗 아키텍처

```mermaid
flowchart LR
    U["🖥️ 브라우저<br/>대시보드"] <-->|HTTP| API

    subgraph P["대시보드 프로세스 (계좌당 1개)"]
        API["FastAPI<br/>BotController"] --> LOOP["run_bot<br/>세션 루프"]
        LOOP --> STRAT["전략<br/>자산배분 · 초단타(동결)"]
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

- 계좌(모의·실전)마다 대시보드 프로세스를 하나씩 띄웁니다. 봇은 그 안의 서버 루프에서 돕니다.
- 봇은 상태를 `BOT_STATE` 에 쓰고, 대시보드는 읽기만 합니다.
- 모든 KIS 호출은 `kis_auth._url_fetch` 한 곳을 지납니다.

## 🧭 전략 이력

| 기간 | 전략 | 결과 |
|:---:|---|---|
| 2026-08 ~ 11 | **초단타** — 1초 호가로 돌파·되돌림 진입, 트레일링·손절, 인버스 짝 매매 | ❌ 사전 등록 재검증 **미통과** → 실전 종료, 코드 동결 |
| 2026-11 ~ | **자산배분** — 120일선 추세 / 모멘텀 순환(상위 2종, 월말), 하루 한 번 15:10 재조정, 낙폭 15% 정지 | ✅ 실전 운영 중 |
| 보조 | **뉴스 스탠스** — Claude 가 세계 뉴스를 사건 단위 등급으로 평가하면, 코드의 변환표가 비중을 몇 %p 조정 | ✅ 운영 중 |

## 🔬 초단타를 접은 과정 (사전 등록 판정)

초단타 엔진의 실전 체결은 손익 0 근처에서 맴돌았습니다. 파라미터를 계속 바꾸면 과적합으로 끝날 것이 뻔했기 때문에, 마지막 시험을 **결과를 보기 전에 문서로 먼저 고정**했습니다.

1. **규칙 고정** — 장중 신호 50조합을 7종목·1년 치 1분봉으로 다시 검정합니다. 기준은 비용을 넣고 다중 비교를 보정한 p < 0.05 입니다. ([스펙](docs/superpowers/specs/2026-11-14-scalp-final-test-design.md))
2. **커밋 순서 고정** — 스펙 문서 → 스크립트와 합성 데이터 테스트 → 실행. 결과 머리에는 스펙의 SHA-256·HEAD 커밋·라이브러리 버전을 찍습니다.
3. **재실행 차단** — 판정 실행 기록이 있으면 스크립트가 `--rerun` 없이 다시 돌기를 거부합니다. ([`research_intraday.py`](scripts/research_intraday.py))
4. **판정** — `VERDICT: FAIL`(통과 0조합). 미리 정해 둔 대로 실전 초단타를 끝내고 자산배분으로 넘어갔습니다.

스윙 연구([`research_swing.py`](scripts/research_swing.py))와 오버나잇 보유 연구도 같은 방식(후보 동결 → 판정 1회)을 따릅니다.

## 🛡 실행 계층의 설계 결정

| 문제 | 결정 |
|---|---|
| **주문이 들어갔는지 모를 때**<br/>(응답 끊김) | 다시 보내지 않습니다. 주문을 '결과 불명'으로 묶고, 잔고·미체결 조회로 확정할 때까지 그 종목의 다음 결정을 막습니다 |
| **조회 실패** | 실패를 '0주'로 취급하지 않습니다. 조회 함수는 실패(`None`)와 '없음'을 구분하고, 대조는 줄이는 방향으로만 합니다 |
| **큰 주문 사고** | 1회 주문 상한을 **설정 저장 때와 주문 직전에 두 번** 검사합니다. 올리려면 확인 문구를 입력해야 하고, 실전 최대치는 `.env` 가 정합니다 |
| **급락** | 킬 스위치는 미체결 취소 → 전량 매도 → 매수 차단 순으로 움직입니다. 자산배분은 낙폭 한도에서 멈추고, 사람이 '재개'를 눌러야 다시 투자합니다 |
| **프로세스 재시작** | 봇 포지션을 파일에 남기고, 세션 시작 때 계좌와 대조해 되돌립니다. 봇 기록 밖의 보유는 건드리지 않습니다 |
| **AI 판단 실패** | 뉴스 스탠스는 어떤 실패든 '스탠스 없음'으로 돌아가 주문 경로를 막지 않습니다(fail-open). 시그널 검토기는 반대로 실패하면 거절합니다(fail-closed) |
| **KIS API 제약** | 한 관문에서 레이트 리밋·재시도·타임아웃·토큰 재발급을 처리합니다. 실패 로그 문구는 로그 분석기의 정규식과 짝을 이룹니다 |
| **실시간 ≠ 백테스트** | 초단타 엔진은 주문하지 않고 결정만 돌려주는 순수 로직입니다. 그래서 실시간 루프와 틱 재생 백테스트가 같은 코드를 씁니다 |
| **노트북 절전·네트워크 끊김** | 세션 동안 Windows 대기를 막고, 끊김·복구를 감지하고, 놓친 재조정을 안내합니다. 전날 계획을 다음 날로 잇지 않습니다 |

## 🧰 운영 도구

- **📊 대시보드** — 모의·실전을 별도 프로세스로 띄웁니다. 시작·정지, 설정, 자산 추이, 이벤트·오류 요약, 경고 칩을 보여 줍니다. 루프백·허용 Host·전용 헤더가 아닌 요청은 막습니다.
- **📝 로그 분석** — 모든 이벤트를 jsonl 로 남기고 매일 보고서를 만듭니다. 오류 유형별 발생 위치, KIS 실패 원인, 실제 체결 대조, 섀도 매매 비교가 들어갑니다.
- **🔔 디스코드 알림** — 킬 스위치·오류·연결 끊김·장 마감 요약.
- **🤖 Claude Code 연동** — `/news` 명령([`news.md`](.claude/commands/news.md))이 웹 검색으로 사건을 평가하고, 검증을 통과한 JSON 만 저장합니다. 대시보드가 평일 장중에 `claude -p` 로 자동 실행할 수도 있습니다.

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
| 정적 검사 | `ruff` 린트(E9·F·B), 모든 함수에 한국어 docstring·타입 힌트 |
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

📘 설치·운영·문제 해결은 [사용 설명서](docs/USER_GUIDE.md), 모듈 구조와 데이터 흐름은 [아키텍처 문서](docs/Architecture.md)에 있습니다.

## 📁 저장소 구성

<details>
<summary>펼쳐 보기</summary>

| 경로 | 내용 |
|---|---|
| `main.py` | 봇 오케스트레이션: 종목별 틱 처리·주문, 킬 스위치, 세션 루프 |
| `kis_auth.py` | KIS 인증·토큰 캐시, 모든 REST 호출의 관문 |
| `strategy_builder/core/` | 조회·주문 실행·잔고·호가 폴링·호가 단위·지표 |
| `strategy_builder/strategies/` | 자산배분, 뉴스 스탠스 변환, 초단타 엔진(동결), 시장 스탠스, 섀도 매매 |
| `strategy_builder/runtime/` | 자산배분 실행기, 설정·프리셋, 봇 상태, 로그 분석, 체결 대조, 알림 |
| `dashboard/` | 관리 대시보드 (FastAPI + `static/`) |
| `scripts/` | 틱 재생 백테스트, 사전 등록 연구 스크립트, 로그 보고서, 체결 채우기 |
| `docs/superpowers/specs/` | 기능별 설계 스펙 (결정과 그 이유) |
| `tests/` | pytest 테스트 (공용 픽스처는 `conftest.py`) |

</details>

> [!NOTE]
> 코드 주석의 `research-log §…`·`MEMORY §…` 는 공개하지 않는 개인 운영·연구 기록(실계좌 수치 포함)을 가리킵니다.
> KIS 공식 샘플 코드는 이 저장소에 넣지 않았습니다. 원본은 [koreainvestment/open-trading-api](https://github.com/koreainvestment/open-trading-api)에 있습니다.

## 📄 라이선스

[MIT](LICENSE)
