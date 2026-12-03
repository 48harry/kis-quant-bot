# 외부 퀀트 시스템 벤치마크 조사 (2026-11-27)

상태: 조사 문서(2026-11-27). 이후 구현한 항목: §2-4 재조정 전 미체결 청소(2026-11-28). 나머지는 코드·설정을 바꾸지 않았다.

## 0. 요약

가져올 만한 것은 새 전략보다 **운영·회계·측정 보강**이 먼저다. 외부 시스템과 비교해 가장 큰 빈틈은 네 가지다. 증액을 앞두고 입출금이 낙폭으로 보이는 문제, 놓친 날과 마감 작업을 기록하거나 따라잡지 못하는 문제, 체결 비용을 백테스트 가정(편도 0.05%)과 대조하지 못하는 문제, 재시작 뒤 이전 실행이 남긴 미체결을 보지 못하는 문제다. 전략 쪽에서 근거가 가장 강한 것은 **겹치는 트랑슈 결정**이다. 결정일 운(연 13.85~17.62%)에 대한 표준 처방이라 rotation 의 가장 큰 불확실성을 직접 겨눈다. 다만 rotation 스펙 계약을 바꾸므로 사전 등록 평가와 사용자 결정이 먼저다. 카나리·방어 슬리브는 조사한 범위에서 15% 정지와 '늘 투자'를 함께 겨누는 유일한 공개 설계다. 그러나 미국 자료로 표본 내 최적화한 결과이고, 우리 6종 순환 탈락 기록과도 겹쳐서 연구 전용으로 둔다. 우리 핵심 설계(LLM 은 등급만, 숫자는 코드, 실패 = 중립 / 결과 불명 주문 확정 / 스프레드 상한)는 외부 시스템과 같거나 앞선다.

| 순위 | 후보 | 출처 시스템 | 우리 지금 | 기대 효과 | 공수 | 사용자 결정과 충돌 |
|---|---|---|---|---|---|---|
| 1 | 입출금 감지·비례 고점 보정 (+예산 대비 낙폭 병기) | Portfolio Performance, LEAN | 없음 (손으로 하는 순서만) | 높음 | M | 고점 자동 보정은 MEMORY §3-8 의 '고점 자동 재설정 없음' 설계를 바꿈 - 알림 + 확인 버튼 방식이면 약화 아님 |
| 2 | 놓친 날 확정 기록·마감 작업 따라잡기 (안내 문구 정정 S / 따라잡기 재시도 M) | APScheduler | 일부 (장중 루프 안에만 안내) | 높음 | S + M | 재개 여부는 사용자 결정 (2026-11-20 '기록만', 수정 보류 이력 - MEMORY §3-8) |
| 3 | 체결 비용(도착가·종가 대비 bps) 조인·보고 | Implementation shortfall / TCA | 재료만 있음 | 높음 | S~M | 없음 |
| 4 | 재조정 시작 전 미체결 청소 (2026-11-28 구현) | NautilusTrader | 구현됨 | 높음 (드문 사고 방지) | S~M | 없음 |
| 5 | 정지 횟수·예상 범위 부트스트랩 + 재개 지연 민감도 (연구 도구) | arch, Freqtrade, Kaminski-Lo | 단일 값 (13.75년 9번) | 높음 | M | 없음 (고지용) |
| 6 | 실패 상태 전이식 로그 (첫 실패·반복 요약·회복) | Alertmanager | 없음 (매번 경고) | 중간 | S | 없음 |
| 7 | 조기 종료 폴링 (30초 고정 대기 완화) | NautilusTrader, KIS 샘플 | 없음 | 중간 | S | 없음 |
| 8 | 급변 봉 승인 목록 | pysystemtrade | 일부 (해제 방법 없음) | 중간 | S~M | 데이터 검사 우회라 실전 확인 문구 필요 |
| 9 | 뉴스 출처 독립성 쓰기 검증 | FARSIGHT | 프롬프트에만 | 중간 | S | 없음 |
| 10 | 겹치는 트랑슈 결정 | Newfound Research | 연구 진단만 | 높음 (불확실) | M | rotation 스펙 1-1 '월말 결정·유지' 변경 |
| 11 | 카나리 breadth + 방어 슬리브 (+빠른 모멘텀) | Keller BAA/DAA | 통로만 (`alloc_cash_code`) | 높음 (불확실) | L | '늘 투자'·C안 불채택과 충돌 |
| 12 | 신규 high/extreme 사건 확인 단계 | FARSIGHT | 없음 | 중간 | S~M | 없음 |
| 13 | 낙폭 판정 분모를 예산 기준으로 | LEAN, Freqtrade | 대상 자산 기준 | 낮음~중간 | S | 15% 정의 변경 (강화 방향) |
| 14 | 과적합 통계 묶음 (DSR·PBO·SPA) | Bailey·López de Prado, pypbo, arch | 없음 (격자 코드 미보관) | 중간 | M~L | 없음 |
| 15 | 뉴스 스탠스 일별 반사실·플라시보 평가 (출처 미검증) | Lopez-Lira & Tang 등 | 일부 (재조정 때만 기록) | 높음 | M | 없음 |
| 16 | 입출금 중립 성과(TWR)·추적 오차 보고 | Portfolio Performance | 없음 | 중간 | M | 없음 |
| 17 | KRX 장 달력 (출처 미검증) | exchange_calendars | 일부 (실전만 휴장일 API) | 중간 | M | 없음 |
| 18 | 오프셋 합의도 진단 | Newfound Research | 일부 (순위만 기록) | 중간 | S | 없음 |
| 19 | ETF NAV·괴리율 기록 | KIS 샘플, KRX | 없음 | 중간 | M | 없음 |
| 20 | 디스코드 알림 소리 등급 | Freqtrade, Discord | 일부 | 낮음 | S | 없음 |
| 21 | 외부 데드맨 핑 (옵션) | healthchecks.io | 없음 | 중간 | S | Wi-Fi·배터리 선호와 약하게 충돌, 외부 서비스 |
| 22 | 세션 주문 횟수 상한·가격 이탈 검사 | NautilusTrader | 일부 | 낮음 | S | 없음 |
| 23 | 호가 잔량 기록 | NautilusTrader | 파싱만 하고 버림 | 낮음 | S~M | 없음 |
| 24 | 잔량 시간외 종가 경로 | KRX | 없음 | 중간 (불확실) | L | 15:18 마감 결정과 충돌 |
| 25 | 세후 모형 옵션 (연구·보고) | KB자산운용 등 | 오버나잇 연구에만 | 중간 | M | 없음 |
| 26 | 티어시트 지표 (수면 아래 기간 등) | QuantStats | 없음 | 낮음 | S | 없음 |
| 27 | 스탠스 메타데이터 기록 (출처 미검증) | 논문·ai-hedge-fund | 없음 | 중간 | S | 없음 |
| 28 | 시장 확인 게이트 (뉴스 등급 상한) | FreqAI (유비) | 프롬프트에만 | 중간 | M | 없음 |

1~9 = 1등급(§2-1~§2-9), 10~13 = 2등급(§3-1~§3-4), 14~28 = 3등급(§4-1~§4-15). 순위 순서가 곧 절 순서다. 3등급 안의 순서는 엄밀한 우선순위가 아니다.

기준: 기대 효과 높음 = 실제 돈이나 실전 안전장치에 바로 닿음, 중간 = 운영 판단·측정이 좋아짐, 낮음 = 편의. 공수 S = 함수 하나와 테스트 몇 개, M = 여러 모듈·상태 파일·보고서까지, L = 연구(사전 등록) + 설계 + 구현. 본문의 임계값(0.5%·3만원·10번째·3~5초·±10% 등)은 모두 초안 값이고 구현 설계 때 정한다. 절 제목 괄호의 R1-01 같은 번호는 조사 노트(`logs/research/benchmark-survey-2026-11-27/notes/`, git 제외) 안의 후보 번호다.

## 1. 조사 범위와 방법

**범위.** 여섯 영역을 조사했다. (R1) TAA·모멘텀 순환 로직: Newfound Research, Keller BAA/DAA/HAA, CXO SACEMS, GEM 백테스트 글. (R2) 집행 품질·한국 시장 구조·KIS API: LEAN 실행 모델, NautilusTrader, implementation shortfall 문헌, KRX 규정 페이지, KIS `open-trading-api` 공식 샘플, python-kis. (R3) 위험 통제·현금흐름 회계·세금: NautilusTrader RiskEngine, pysystemtrade, LEAN 위험 모델, Freqtrade 보호 기능, Portfolio Performance, Kaminski-Lo, Daniel-Moskowitz, ETF 세금 자료. (R4) 운영·관측·데이터: Freqtrade 텔레그램, APScheduler, healthchecks.io, Alertmanager, pysystemtrade 가격 검사, exchange_calendars, keyring. (R5) 연구 방법·과적합: DSR, PBO(CSCV), arch SPA/StepM·블록 부트스트랩, QuantStats. (R6) LLM 매매 프레임워크: TradingAgents, ai-hedge-fund, FreqAI, FARSIGHT, LLM 뉴스 신호·선행 편향 논문.

**검증.** 후보마다 두 가지를 다시 확인했다. (1) 코드 대조: 우리 코드에 이미 있는지 Grep/Read 로 보고 `파일:줄` 을 남겼다. 이 문서의 '우리 지금' 은 이 대조 결과를 따른다. (2) 출처 대조: 인용이 주장을 뒷받침하는지 confirmed / partial / unverified 로 다시 봤다. unverified 후보는 3등급에 두고 그렇게 적었다. 여러 영역에서 같은 메커니즘이 나오면 한 항목으로 합치고 출처를 함께 적었다.

**한계.** 상당수 논문은 초록이나 검색 요약만 읽었고 PDF 본문은 추출하지 못했다(DSR 원문, CSCV 절차, Kaminski-Lo 본문, arXiv 2606.08283 등). 외부 백테스트 수치는 대부분 미국 자료이고, 국내 상장 ETF·정수 주식·원화 조건을 반영하지 않는다. KIS 문서 포털은 JS 렌더링이라 주문구분 전체표·ETF 허용 여부·NAV 필드명을 직접 읽지 못했다. Hummingbot, LEAN live, OctoBot, Zipline, FinMem·FinRobot·Qlib, 국내 플랫폼(IntelliQuant·GenPort 등)은 예산상 읽지 않았다.

**대체거래소(NXT)와 장 마감 동시호가.** 2025-03 에 개장한 대체거래소(넥스트레이드)와 KIS 의 거래소 선택(SOR)은 이번에 조사하지 않았다. 지금 경로에는 닿지 않는다. 시세·호가 조회는 시장 구분 `J`(KRX)다(`data_fetcher.py:753` 등). 주문은 기본인 예전 TR 이 거래소 구분 인자 없이 나가고, 새 TR 을 켜도 `EXCG_ID_DVSN_CD="KRX"` 로 고정된다(`kis_tr.py:75`, `data_fetcher.py:1336`). 대체거래소가 ETF 를 다루는지, 라우팅을 바꿀 가치가 있는지는 따로 확인할 일이다. 재조정 마감 15:18 은 15:20 장 마감 동시호가 전, LP 호가가 있는 동안 끝내려는 값이다(`alloc_runner.py:64`). 라운드마다 우리 미체결을 취소하므로(`_settle`) 보통은 동시호가로 넘어가지 않는다. 다만 미체결 조회나 취소가 실패한 주문은 남을 수 있다.

**미조사 영역.** 다음은 이번 조사에서 한 줄도 다루지 못했다. 후보로 올리기 전에 따로 볼 일이다.
- 계좌 유형: 이 문서는 일반 위탁(과세) 계좌를 가정한다. ISA·연금저축·IRP 는 기타 ETF 과세 방식이 달라 세후 수익과 교체 비용이 크게 갈릴 수 있으나 조사하지 않았다(§4-12).
- 분배금·분배락: 분배금 과세, 그리고 분배락이 낮은 종가로 나타나 모멘텀 수익률·±25% 급변 검사(§2-8)·입출금 잔차(§2-1)에 섞이는 상호작용. 일봉이 분배 수정 가격인지도 확인하지 않았다.
- 환헤지(H) 상품의 헤지 비용: 선물·환헤지 비용이 추적 오차로 나타나는 크기.
- 143850 유동성: 하루 거래량 수천 주로 얇다(MEMORY §3-8). 예산 증액 때 호가 영향·미체결 잔량이 커질 수 있다. 같은 지수 대체 ETF 는 별도 작업으로 기록돼 있다.
- ETF 상장폐지·합병·거래정지: 대상 종목이 청산·정지될 때 계획·주문·낙폭 점검이 어떻게 동작하는지.

## 2. 1등급: 바로 붙일 만한 것

설계상 전략 수익을 바꾸지 않는 운영·집행·회계·데이터 보강이다. 그래도 실전 안전장치를 건드리는 항목(1 낙폭 기준 고점, 8 데이터 검사)은 사용자 확인이 필요하고, 2 는 사용자가 수정을 보류한 이력이 있다.

### 2-1. 입출금 감지와 비례 고점 보정 (R3-01, R3-02 병기, R3-05 일부)

**무엇.** 낙폭 점검(600초)마다 시세 변동으로 설명되지 않는 자산 변화를 잔차로 계산한다. 자산은 낙폭과 같은 `equity()` = 총평가 − 대상 밖 보유 평가다(`alloc_runner.py:652`). `F = E_now − E_prev − Σ q_prev,i × (p_now,i − p_prev,i)`. 체결은 현금과 주식의 교환이라 총평가가 거의 안 변한다. 그래서 그 구간에 주문이 없고 `|F| > max(자산 0.5%, 약 3만원)` 이면 외부 흐름으로 본다. 반영은 `peak *= E_now / (E_now − F)` 로 한다. 낙폭 % 를 그대로 유지해서 가리지도 키우지도 않는다. 같은 자리에서 예산 < 자산일 때 '예산 대비 손실 %' 도 함께 표시한다(정지 판정은 그대로).

**어디서.** Portfolio Performance 는 입출금을 성과 중립 이체로 다룬다 ([문서](https://help.portfolio-performance.info/en/reference/view/reports/performance/calculation/)). LEAN `MaximumDrawdownPercentPortfolio` 는 기준(시작 가치 / 직전 최고)을 고를 수 있지만 입출금 보정은 문서에 없다 ([LEAN 위험 모델](https://www.quantconnect.com/docs/v2/writing-algorithms/algorithm-framework/risk-management/supported-models)). 잔차 감지와 비례 보정 자체는 NAV/TWR 일반 원리를 우리 쪽에 맞춘 설계다. 어느 시스템이 이 로직을 그대로 구현한 것은 아니다.

**우리 지금.** 없음. `check_drawdown`(`alloc_runner.py:1145`)은 `equity()`(`:652`)와 고점만 비교한다. 비례 보정 도구 `AllocState.rebase_peak`(`alloc_state.py:139`)와, 그것을 쓰는 선례 `_apply_news_setting`(`alloc_runner.py:595-617`, `peak_rebase` 기록 + 알림)는 이미 있다. 출금은 손으로 하는 순서(`USER_GUIDE.md:811-812`)뿐이다. 비대칭도 있다. 낙폭 중 입금은 낙폭을 가려 정지를 둔하게 만든다(고점 100, 현재 90, 입금 100 → 0% 로 보임). 매수는 예산에 묶이는데(`:873` `budget=min(lim.budget, eq)`) 낙폭은 대상 자산(`equity()`) 전체 기준이라, 증액 직후 예산을 올리기 전에는 놀고 있는 현금이 낙폭을 희석한다.

**붙인다면.** `check_drawdown` 의 `_apply_news_setting` 뒤에 `_apply_flow(acct)` 를 둔다. 직전 스냅샷(총평가·수량·종가)은 `AllocState` 에 원자 저장해 재시작에도 유지한다. 기본 동작은 '감지 → 알림 + 대시보드 확인 버튼 → `rebase_peak` + `peak_rebase(reason=flow)` 기록' 으로 한다. 흐름은 alloc 기록에 `flow` 한 줄로 남겨 나중에 성과 보고(§4-3)의 재료로 쓴다. 손으로 하는 순서는 폴백으로 남긴다.

**주의.** 오탐 원인이 많다. KIS `tot_evlu_amt` 가 D+2 정산 중 예수금을 어떻게 세는지 모른다. 재조정 당일 매도 대금, 분배금, 수수료, 세금 원천징수, 장중 호가 갱신 시차도 잔차에 섞인다. 대상 밖 보유도 원인이다. 같은 계좌에서 사용자가 대상 밖 종목을 사면 현금이 대상 밖 평가로 옮겨 `equity()` 가 줄어 출금처럼 보이고, 팔면 입금처럼 보인다. 위성 설정 전환(`_apply_news_setting`)은 대상 종목 집합을 바꾸므로, 직전 스냅샷을 같은 대상 집합으로 다시 잡은 뒤 잔차를 계산해야 한다. 그래서 주문이 있던 구간은 체결 뒤 스냅샷을 다시 잡고, 임계는 예산 대비로 보수적으로 둔다(1000만원이면 0.5% = 5만원). 자동 반영은 입금 때 낙폭 은폐, 출금 때 가짜 정지 양쪽 모두 실제 돈에 영향을 준다. 실전 안전장치 변경이므로 사용자 확인 뒤 구현하고, 모의에서 잔차 분포부터 본다. KIS 입출금 내역 전용 조회는 찾지 못했다.

### 2-2. 놓친 날 확정 기록과 마감 작업 따라잡기 (R4-01)

**무엇.** 재조정은 목표 대비 편차로 매번 다시 계산하므로 놓친 날을 늦게 거래하지 않는다. 대신 사유를 확정 기록한다. grace 는 실행 시각~`EXEC_DEADLINE` 으로 둔다. 거래가 아닌 마감 작업(전 거래일 `record_fills`, `end_of_day` 고점 갱신)은 직전 미완 거래일 하나로 합쳐 다음 시작이나 깬 직후 한 번 재시도한다. 15:18~15:30 에 깨면 지금은 '계좌 조회 실패 반복' 이라고 나오는데, 이를 '재조정 시각·마감을 지나 깨어남' 으로 바로잡는다.

**어디서.** APScheduler 는 놓친 실행마다 `misfire_grace_time` 과 비교해 실행 여부를 정하고, `coalesce` 로 쌓인 실행을 한 번으로 합친다 ([APScheduler 3.x](https://apscheduler.readthedocs.io/en/3.x/userguide.html)).

**사용자 결정.** 이 두 운영 빈틈(재조정·마감을 모두 지나 깨어나면 안내 없음, 깬 직후 `close_of_day`·`end_of_day` 실패 뒤 재시도 없음)은 2026-11-20 배터리 절전으로 발견됐고, 사용자가 '기록만' 하고 수정은 보류하기로 했다(MEMORY §3-8, research-log §2-35). 재개 여부는 사용자가 정한다. 나눈다면 (a) 안내 문구 정정(S)과 (b) 마감 작업 따라잡기 재시도(M)는 독립적으로 고를 수 있다.

**우리 지금.** 일부. 늦은 시작·계획 실패 안내는 `while market_open()` 루프 안(`alloc_runner.py:1295-1305`)에만 있다. 마감 뒤 시작이면 안내가 없고, 틀린 원인 문구가 `~1305` 에 있다. `end_of_day`(`:1206-1213`)는 계좌 조회 실패면 조용히 return 한다. `main.close_of_day`(`main.py:2437`)의 `record_fills` 는 재시도가 없다. `alloc_state.py` 에는 `last_rebalance` 만 있다. 장 열린 동안 마감 시각을 넘겨 시작하는 경우의 루프 안 안내는 이미 있다.

**붙인다면.** `run_alloc_session` 루프 앞에 '마감 이후 시작' 분기와 원인 구분을 둔다. `alloc_state.py` 에 `last_close_day`·`last_outcome`(done / skipped_late / plan_failed / missed)을 원자 저장으로 추가한다. 따라잡기는 `record_fills(day=직전 거래일)`(day 인자가 이미 있음)과 고점 갱신 한 번으로 한정하고 디스코드 한 줄로 알린다. 가짜 시계(15:19, 15:40, 다음 날 아침)로 테스트를 고정한다.

**주의.** 늦은 주문으로 번지면 안 된다(낙폭·킬 스위치 계약과 얽힘). '직전 거래일' 은 휴장일을 모르면 틀릴 수 있다(§4-4 달력과 관계). 범위는 절전 대응이 아니라 기록·알림 정정으로 한정한다. 깨어나지 못한 시간을 막거나 줄이는 기능(깨우기·절전 차단·매수 차단)은 포함하지 않는다 - 사용자는 Wi-Fi·배터리 끊김을 막는 기능을 원하지 않는다. 따라잡기도 깨어난 뒤 이미 놓친 기록을 채우는 것뿐이다.

### 2-3. 체결 비용 조인과 보고: 도착가·종가 대비 bps (R2-01, R3-06, R5-05 일부)

**무엇.** 장 마감 뒤 `fills-날짜.jsonl` 의 종목·방향별 체결 평균가(수량 가중)를 같은 날 재조정 계획의 호가 중간가와 당일 종가에 맞춰 붙인다. 지표는 넷이다. (a) 도착 슬리피지 = `side × (체결평균 − 도착중간가) / 도착중간가 × 1e4`. (b) 종가 괴리 = 같은 식을 당일 종가로(백테스트의 종가 체결 가정과 직접 비교). (c) 기회 비용 = 못 채운 수량 × (종가 − 도착중간가). (d) 반 스프레드. 재주문·취소 횟수도 같이 쓴다. 누적 중앙값이 편도 5bp 가정을 넘으면 보고서에 경고한다.

**어디서.** Implementation shortfall 은 의사결정가와 체결가의 차이를 지연·실행·기회 비용으로 나눈다 ([Wikipedia](https://en.wikipedia.org/wiki/Implementation_shortfall)). 주문 수준 IS(bps) 식과 스프레드 성분 분리는 [QuestDB 쿡북](https://questdb.com/docs/cookbook/sql/finance/implementation-shortfall-order.md)에 있다(이 페이지는 다시 열어 확인하지 못함). R3-06·R5-05 의 슬리피지 집계는 같은 메커니즘이라 여기에 합쳤다.

**우리 지금.** 재료만 있다. 재조정 계획 `prices` = 호가 중간가(`alloc_runner.py:891`, `:915`). `_SideLog.fills` 는 '잔고 차 × 주문가' 라 실제 체결가가 아니다(`:371-375`). 실제 평균가는 `data_fetcher.py:1221`(`avg_prvs`) → `fills_report.py:68` 에 있다. `alloc_report.py` 에는 fills·슬리피지 조인이 없다. 당일 종가는 어디에도 기록되지 않는다. 실전은 아직 주문 0건이라 표본이 없다.

**붙인다면.** 순수 함수를 `alloc_report.py`(또는 `fills_report.py`)에 두고, fills 로더를 재사용해 자산배분 절에 표를 추가한다. 라운드별 도착가가 필요하면 `_place_round` 의 `q.mid` 를 order 기록(`:431`)에 같이 남긴다. 당일 종가는 `end_of_day` 에서 eod 줄에 남기거나, 다음 날 세션 시작 때 받는 일봉으로 계산한다. `logs/daily` CSV 는 갱신이 멈춰 쓸 수 없다.

**주의.** 중간가는 15:10 시작 시점 값이고 주문은 상대 최우선 호가라 도착 슬리피지는 구조적으로 반 스프레드 이상으로 나온다. 기준을 명시해야 한다. 같은 날 수동 매매가 섞이면 종목 단위로 오염된다. rotation 은 재조정이 월 1~2회라 해석은 오래 쌓인 뒤에 한다. 모의 체결가는 신뢰도가 낮을 수 있어 경고는 실전 표본 기준으로 한다. fills 파일이 없으면 '표본 없음' 으로 둔다.

### 2-4. 재조정 시작 전 미체결 청소 (R4-06)

**무엇.** `_rebalance` 계좌 조회 직후 `broker.pending()` 으로 오늘 미체결을 읽는다. 대상 종목의 미체결이 있으면 취소하고 새 잔고로 다시 계산한다. 조회가 실패하면(None) 그날 매수만 보류한다.

**어디서.** NautilusTrader 는 트레이더 구성요소를 시작하기 전에 거래소 보고서로 주문·포지션을 맞추고, 가동 중에도 미체결을 계속 점검한다 ([Nautilus live](https://nautilustrader.io/docs/latest/concepts/live/)). 문서 세부는 다시 확인하지 않았다.

**우리 지금.** 일부. `_rebalance`(`alloc_runner.py:856-`)는 보유 주수만으로 목표를 계산하고, `pending()` 은 이번 라운드 정리(`_settle`, `:449-488`)와 청산(`:1190-1195`)에서만 부른다. `_record("order")`(`:431`)는 `place` 뒤에 쓴다. 그래서 재조정 도중(주문 뒤 30초 취소 전) 프로세스가 죽었다가 같은 날 다시 뜨면, 이전 미체결은 새 실행이 보지 못해 같은 종목을 이중으로 살 수 있다.

**붙인다면.** 청산 경로의 패턴(`pend = broker.pending()` → 대상 종목 우리 주문 취소)을 `_rebalance` 와 `RoundTrader` 시작에 복제한다. 주문 전 의도(intent)·응답 뒤 ack 두 줄 기록은 단순판이 부족할 때만 추가한다. 먼저 테스트로 재현한다.

**구현(2026-11-28).** `AllocRunner._cancel_leftovers`: 계좌·뉴스 설정 반영 직후 대상 종목(`universe()`)의 미체결을 모두 취소하고, 취소했으면 계좌를 다시 읽는다. 미체결 조회·취소 실패는 '매수만 보류' 대신 `retry`(주문 없이 1분 뒤 다시)로 했다. 남은 주문을 모르는 동안 매도도 내지 않는 쪽이 단순하고, 대부분 다음 시도가 풀어 준다. 마감까지 못 하면 세션 error 가 그 사유를 적는다. 대상 종목의 직접 낸 주문도 취소하는 범위는 낙폭 청산(`liquidate`)과 같다. dry run 은 취소하지 않는다. 계약은 MEMORY §3-8, 사용법은 USER_GUIDE 7-4.

**주의.** 창이 30초라 드문 사고다. KIS 매수가능금액이 미체결 예약금을 이미 빼서 일부 막을 수도 있다(확인 못 함). 사용자가 직접 낸 같은 종목 주문을 건드리지 않게 대상을 한정해야 한다. 모의 서버가 미체결 조회를 지원하는지 확인이 필요하다. 이 항목은 두 배 주문 방지 계약을 강화한다.

### 2-5. 정지 횟수·예상 범위 부트스트랩과 재개 지연 민감도 (R5-04, R5-06, R3-04) - 연구 도구

**무엇.** 자산 일별 수익률 벡터를 같은 날짜 블록으로 재표집하고 순환 규칙과 15% 정지를 다시 돌린다. CAGR·최대 낙폭·수면 아래 기간·10년당 정지 횟수의 분위수를 낸다. 재개 규칙은 변수로 둔다. 지연은 {0, 5, 21거래일, 다음 월말}로 하고, 재개 시 고점 = 그때 자산으로 둔다. 결과는 USER_GUIDE 기대치 절에 h개월 누적수익·낙폭 5~95% 띠로 미리 적는다. 띠 밖으로 나가면 '검토 요청' 알림만 보내고 자동 행동은 없다.

**어디서.** arch 의 `StationaryBootstrap`·`conf_int`·`optimal_block_length` ([arch 부트스트랩](https://bashtage.github.io/arch/bootstrap/timeseries-bootstraps.html)). 수익이 iid 면 손절 프리미엄은 음수이고 모멘텀·체제 전환일 때만 이득이라 재진입 규칙이 결과를 가른다 ([Kaminski-Lo 2014](https://dspace.mit.edu/bitstream/handle/1721.1/114876/Lo_When%20Do%20Stop-Loss.pdf), 초록 수준 확인). Freqtrade 는 보호 기능을 백테스트에서 명시적으로 켜야 반영하고, `stop_duration` 으로 정지 기간을 모형화한다 ([Freqtrade plugins](https://www.freqtrade.io/en/stable/plugins/)). 샤프 t검정이 쇠퇴 판단에 약하다는 지적은 [IBKR Quant](https://www.interactivebrokers.com/campus/ibkr-quant-news/why-you-cant-tell-if-your-strategy-stopped-working-statistically-speaking/)에 있다(직접 열람 못 함).

**우리 지금.** 단일 값만 있다. rotation 15% 정지 근사는 13.75년 9번이다(research-log §3 의 2026-11-20 늘 투자 격자 항목). 즉시 재개(14.77% / -34.28%)와 재개 안 함은 이미 비교했다(`docs/superpowers/specs/2026-11-20-alloc-rotation-design.md:32`). 중간 지연과 분포는 없다. `research_allocation.py` 에는 정지 로직이 없고, `research_overnight.py:146` `halt_count` 는 오버나잇 전용이다. 9번을 낸 스크립트는 `scripts/` 에서 찾지 못했다. `USER_GUIDE.md:804` 는 단일 기대치뿐이다.

**붙인다면.** 개발용(`--dev`) 연구 함수로 새로 만든다(예: `scripts/research_overfit.py`, numpy 직접 구현, pytest). 결과는 research-log 와 USER_GUIDE 기대치 절에 둔다.

**주의.** 블록 63~126일은 252일 모멘텀 신호를 깨서 추세 우위를 지운다. 252일 근처 블록도 민감도에 넣는다. 전략 순수익 열만 재표집하는 방식은 정지 규칙을 경로 의존으로 돌릴 수 없어 부적합하다. 13.75년 표본이라 구간은 매우 넓다. 이 결과는 15% 유지 결정을 바꾸는 근거가 아니라 고지용이다. 띠의 해석과 최소 관찰 기간은 사용자와 정한다.

### 2-6. 실패 상태 전이식 로그 (R4-03)

**무엇.** 연속 실패 카운터와 시작 시각을 둔다. 첫 실패에 경고 한 줄, 이후 10번째(약 10분)마다 '아직 실패 N회, M분째', 성공하면 '회복 (N회, M분)' 을 쓴다. 계획 재시도와 재조정 retry 에도 같은 작은 헬퍼를 쓴다.

**어디서.** 일반적인 알림 묶음·중복 제거 패턴이다 ([Alertmanager](https://prometheus.io/docs/alerting/latest/alertmanager/)). 이 '첫 실패 / N번째 / 회복' 동작을 그대로 구현한 출처는 아니다.

**우리 지금.** 없음. `alloc_runner.py:1154` 가 실패마다 경고하고 60초 뒤 다시 부른다(`DD_RETRY_SEC=60`, `:73`). 긴 끊김이면 계좌마다 약 160줄이 쌓인다. 디스코드 중복 억제(`notify.py:35`)는 로그 줄에 걸리지 않는다.

**붙인다면.** `alloc_runner.py` 에 `FailureStreak` 같은 헬퍼 하나를 두고 `check_drawdown` 부터 적용한다.

**주의.** 로그 문구 계약: `runtime/log_analysis.py` 정규식과 맞아야 한다. 기존 문구는 유지하고 줄 수만 줄이거나, 정규식을 같이 고친다.

### 2-7. 조기 종료 폴링: 30초 고정 대기 완화 (R2-04)

**무엇.** 라운드마다 30초를 통으로 자는 대신, 몇 초 뒤부터 3~5초 간격으로 미체결을 조회한다. 우리 주문이 모두 사라지고 결과 불명 주문이 없으면 바로 잔고 대조로 넘어간다. 30초 상한과 취소·확정 규칙은 그대로다.

**어디서.** KIS 공식 샘플의 실시간 체결통보(H0STCNI0/9, AES 복호화 필요)가 웹소켓 대안이다 ([ccnl_notice](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/ccnl_notice/ccnl_notice.py)). NautilusTrader 는 폴링·웹소켓 체결을 결정적 trade_id 로 중복 제거한다 ([Nautilus execution](https://nautilustrader.io/docs/latest/concepts/execution/)). 권하는 것은 'REST만' 구조를 지키는 폴링 변형이다.

**우리 지금.** 없음. `FILL_WAIT_SEC=30`(`alloc_runner.py:62`), `:363` sleep → `:364` `_settle`, 결과 불명 확인 대기 `:476`·`:487`. 재사용할 `broker.pending()` 은 `:195`, `:1402` 에 있다.

**붙인다면.** `RoundTrader._trade` 의 sleep 을 폴링 루프로 바꾼다. sleep 주입은 유지해 테스트할 수 있게 한다.

**주의.** `pending()` 이 None(조회 실패)이면 조기 종료하지 않는다. 실패를 '없음' 으로 보지 않는 계약이다. 목록에서 사라졌다는 사실만으로 체결을 단정하지 않고 잔고 대조로 확정한다. 접수 직후 목록 반영이 늦을 수 있다. 모의는 호출 간격이 넓어 레이트 리미터 지연을 고려한다. 이득은 15:18 마감 여유와 가격 노출 시간 단축이고, 주문 수가 느는 증액 뒤에 커진다.

### 2-8. 급변 봉 승인 목록 (R4-04)

**무엇.** ±25% 검사에 걸린 봉을 대시보드에서 확인 문구와 함께 승인하면 (종목, 날짜)를 `alloc_state` 에 저장하고, `make_plan` 은 승인된 봉을 건너뛴다. 새로 걸린 봉은 지금처럼 그날 재조정을 막는다. 새 봉만 검사하는 `checked_through` 워터마크와 변동성 정규화 경고는 승인 목록으로 부족할 때만 추가한다.

**어디서.** pysystemtrade 는 급변 행을 사용자 확인(수락/덮어쓰기) 뒤에만 반영한다 ([manual_price_checker](https://github.com/robcarver17/pysystemtrade/blob/master/sysdata/tools/manual_price_checker.py)). 새 행만, 변동성 정규화(EWM span 500, 임계 8)로 검사한다는 세부는 노트에 있으나 다시 확인하지 못했다 ([merge_data_keeping_past_data](https://github.com/robcarver17/pysystemtrade/blob/master/syscore/pandas/merge_data_keeping_past_data.py)).

**우리 지금.** 일부. `JUMP_MAX=0.25`(`alloc_runner.py:66`)와 `:689-697` 이 450일 창 전체에서 하나라도 넘으면 계획을 보류한다. 해제 방법은 봉이 창 밖으로 나가는 것(약 15개월)뿐이다. rotation 에서는 이것이 '늘 투자' 계약을 깨고, 오염 봉은 252일 수익률을 틀리게 한다.

**붙인다면.** `make_plan` 의 JUMP_MAX 블록, `alloc_state.py` 필드, 대시보드 엔드포인트(실전 확인 문구 규칙)를 고친다.

**주의.** 안전 검사를 우회하는 동작이라 확인 문구가 필요하고, 사용자가 그 봉을 직접 보게 해야 한다(실제 분배·분할로 생긴 정상 급변일 수 있음). 수정주가는 과거 값이 바뀔 수 있다.

### 2-9. 뉴스 출처 독립성 쓰기 검증 (R6-01)

**무엇.** 쓰기 경로에서만 검사한다. severity 가 high/extreme 인 active 사건은 evidence URL 의 등록 도메인이 서로 다른 것 2개 이상이어야 한다. 통신사 재전송 묶음은 1곳으로 세고, `source=user` 는 제외한다. 위반하면 `scripts/news_stance.py write` 가 거부하고 `/news` 가 기존 재시도 경로로 한 단계 낮춘다.

**어디서.** FARSIGHT 는 학술 거래 체계 15개 중 출처 검증과 교차 확인을 함께 쓰는 곳이 없었다고 보고한다. 조작된 헤드라인 하나에 LLM 이 보유 전량을 팔았고, 모델 밖에서 강제하는 장치가 효과적이었다 ([arXiv 2609.19705](https://arxiv.org/abs/2609.19705), 초록 확인). LLM 출력을 믿지 않고 다시 계산해 대조하는 패턴은 ai-hedge-fund 에서 유비로 가져왔다 ([validation.py](https://github.com/virattt/ai-hedge-fund/blob/main/hedge_fund/portfolio/validation.py)). 뉴스 증거 검증기는 아니다.

**우리 지금.** 프롬프트에만 있다(`.claude/commands/news.md:96,142`). `Evidence`(`news.py:160-192`)는 URL 형식만 보고, `Event._check_event`(`news.py:266-284`)에는 도메인 독립성 검사가 없다. 거부 뒤 재시도 안내는 `news.md:284` 에 있다.

**붙인다면.** `strategies/news.py` 에 별도 함수 `check_independence(stance)` 를 두고 `news_stance.py write` 에서만 부른다. 통신사 도메인 목록은 상수로 둔다. `.co.kr` 같은 등록 도메인 처리는 의존성 없이 작게 구현한다. 테스트와 `news.md`·USER_GUIDE·MEMORY §3-9 를 함께 고친다.

**주의.** pydantic 검증 안에 넣으면 봇이 기존 파일을 읽을 때도 돌아 옛 파일이 '스탠스 없음' 이 된다. 그래서 쓰기 전용으로 둔다. 도메인 다양성은 대리 지표라 모델이 URL 을 지어내는 것은 막지 못한다. 실패 = 중립 계약은 그대로다.

## 3. 2등급: 설계와 사전 등록 평가가 필요한 것

전략 로직이나 위험 정책을 바꾼다. 이 저장소의 사전 등록 평가(규칙을 데이터 보기 전에 정하고, 실행 기록이 있으면 재실행 거부)와 사용자 결정이 먼저다. 아래는 선택지이지 권고가 아니다.

### 3-1. 겹치는 트랑슈 결정으로 결정일 운 줄이기 (R1-01)

**무엇.** 결정을 T개 트랑슈로 나눈다(주 4개 또는 일 21개). 트랑슈 j 의 선택은 오프셋 j 의 가장 최근 결정일 종가에서 고른 blend 상위 2종목이다. 목표 비중 = 트랑슈 선택의 평균(각 1/T)이다. 모두 종가에서 다시 계산하므로 상태 파일이 필요 없다. 4트랑슈면 비중이 12.5%p 단위로 움직이고, 교체일에 한 종목 50%p 가 한꺼번에 움직이는 절벽이 낮아진다.

**어디서.** Newfound 는 12-1 모멘텀 월간 재조정에서 21개 오프셋의 연 수익이 9.6~11.1% 로 갈렸고, 21개 균등 혼합이 그 폭을 없앴다고 보고한다 ([Newfound 2018](https://blog.thinknewfound.com/2018/01/quantifying-timing-luck/)). 2013 글은 SPY 10개월 SMA 의 21개 오프셋 총수익이 463~717% 로 갈렸고, 균등 혼합은 회전율이 거의 같았다고 적는다 ([Newfound 2013](https://blog.thinknewfound.com/2013/08/the-luck-of-the-rebalance-timing/)). 세부 수치는 다시 확인하지 않았다.

**우리 지금.** 연구 진단만 있다. 결정일 오프셋 21가지에서 연 13.85~17.62%, 월말은 19백분위(research-log §3)다. 코드는 월말 하나(`allocation.py:156` `month_end_flags`, `:209` `rotation_weights`, `:230` `rotation_pick`)이고, `LOOKBACK_DAYS=450`(`alloc_runner.py:67`), 호출은 `make_plan:740` 이다.

**붙인다면.** 먼저 `scripts/research_allocation.py` 에서 T=1/4/21 을 사전 등록 비교한다(연 수익 범위·낙폭·거래일 수·비용 0.05/0.10%). 통과하면 `month_end_flags` 에 오프셋 인자, `rotation_weights` 에 트랑슈 평균, `RotationPick` 필드 확장을 넣는다. `rank/previous` 를 쓰는 보고서, 뉴스 `stance_weights` 의 '남는 몫 되돌림', `max_share(1/K)` 가정도 같이 점검한다.

**주의.** rotation 스펙 1-1 '월말 결정, 다음 결정일까지 유지' 계약을 바꾼다. K=2·늘 투자 취지는 유지되지만 사용자 결정이 필요하다. 교체가 평균 반 구간 늦어진다. 12.5%p 단계는 폭 5%p 를 넘어 주 1회 매매가 생기고 비용이 는다. 필요 봉은 약 273행이라 450일 창(약 300행) 여유가 작다. 창을 늘리면 ±25% 검사 창도 길어지므로(§2-8) 함께 본다. 100만원 정수 주식에서 2.4%p 단위는 의미가 없어 T=4 가 현실적이다. 공개 근거는 미국 단일 규칙이고 소액 사례는 없다.

### 3-2. 카나리 breadth + 방어 슬리브 (R1-02, R1-04 흡수)

**무엇.** 카나리 군의 빠른 모멘텀이 음수인 개수(nbad)로 방어 비율 `min(1, nbad/B)` 을 정한다(B=1 급전환, B=2 점진). 빠른 모멘텀은 `13612W = (12·r21 + 4·r63 + 2·r126 + 1·r252)/19` 다. r21 항의 가중은 12/19 ≈ 63% 이고, 최근 1개월 수익이 모든 항에 들어가서 합산 비중은 약 40% 다. 순위용 blend 는 그대로 둔다. 방어 몫은 방어 ETF(연구에 후보로 쓴 153130·148070 등)나 골드 중 모멘텀 상위로 채우고, 그것도 음수면 단기채로 채운다.

**어디서.** Keller BAA 는 느린 SMA12 를 선택에, 빠른 13612W 를 카나리에 쓴다. 카나리 4종, B=1, 방어 상위 3이다. 1970~2022 연 14.6%, 최대 월 낙폭 8.7%, 편도 연 회전율 472% 이고, 저자가 13612W 를 표본 내 최적이라고 밝혔다 ([SSRN 4166845](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=4166845), 수치 미재확인). DAA 는 카나리 2종(VWO·BND)이 둘 다 음수면 100% 방어, 하나면 50:50 이다 ([CXO](https://cxoadvisory.com/?p=31391)).

**우리 지금.** 통로만 있다. `alloc_cash_code`(`settings.py:330`, `AllocParams` `:743`), `target_weights` 의 cash_code 열(`allocation.py:295`). 카나리·방어 비율 로직과 13612W 함수는 없다(순위는 `allocation.py:152` blend 뿐). 6종 순환(채권 포함) C안은 낙폭이 같고 수익이 낮아 불채택했다(rotation 스펙 L265).

**붙인다면.** 코드 변경 전에 `research_allocation.py` 새 가족으로 사전 등록 시험한다. 비교 대상은 정지 횟수(9번 → ?), 연 수익, 최대 낙폭, 회전율·비용이다. 통과할 때만 `canary_breadth`·`defensive_pick`·`fast_momentum` 순수 함수를 추가하고 기본은 꺼 둔다. 13612W 값을 계획 기록에만 쌓아 사후 평가하는 안은 월 1회 결정·드문 발동이라 표본이 너무 적어 권하지 않는다.

**주의.** rotation 스펙 §0 '현금 없음·늘 100% 투자' 와 §8 C안 불채택에 걸린다. 채권은 유휴 현금이 아니지만 '하락장에서도 현금으로 피하지 않는다' 는 취지와 어긋날 수 있다. rotation 분기는 지금 현금을 만들지 않으므로 `target_weights` 와 뉴스 되돌림 규칙을 같이 바꿔야 하고, 이는 계약 변경이다. 미국 자료·표본 내 최적화이고 회전율에 민감하다. 국내 채권·달러 ETF 는 상장 기간이 짧다. 1주 = 예산 7~18% 에서 방어 ETF 1종 추가는 정수 주식 오차가 크다. 상관이 1로 모인 하락에서는 방어 자산도 같이 빠질 수 있다. 실전에서 켜려면 확인 문구가 필요하다.

### 3-3. 신규 high/extreme 사건 확인 단계 (R6-04)

**무엇.** 새 high/extreme 사건은 다음 예약 실행(다음 거래일)에서 다시 확인되기 전까지 사건 세기(`event_strength`)에 확인 가중 0.5 를 곱해 반영한다. 직전 스탠스는 이력 파일과 사건 id 로 찾는다. 직전 스탠스가 없으면 제한하지 않는다. 한도 3개는 그대로 두고 변화 속도만 낮춘다. 요인별 `|Δg|` 를 자르는 안보다 이 변형이 단순하다.

**어디서.** FARSIGHT 는 헤드라인 하나가 전량 매도를 일으키는 위험과 모델 밖 강제 장치를 권고한다 ([arXiv 2609.19705](https://arxiv.org/abs/2609.19705)). 다만 이 논문이 권하는 것은 신호 속도 제한이 아니라 정지·한도다.

**우리 지금.** 없음. 사건 세기 가중표 `PRICED_W`·`PERSIST_W`(`news.py:64-65`), 나이 감쇠가 들어간 사건 세기 `event_strength`(`:601`), 요인 상한 ±2.5(`FACTOR_CLIP`, `:514`)만 있다.

**붙인다면.** `strategies/news.py` 순수 함수 + `runtime/news_stance.py` 이력 읽기. 실패하면 제한 없이 지금 값(중립 계약과 충돌 없음).

**주의.** 진짜 충격(전쟁 발발 등)에 하루 늦게 반응하는 비용이 있다. 효과 수치 근거는 없다. §2-9 와 목적이 겹치므로 그 뒤에 보고, 하나로 충분하면 뺀다. 뉴스 틸트 효과를 바꾸므로 §4-2 평가 데이터로 판단한다. 고치면 MEMORY §3-9·`news.md`·USER_GUIDE 를 같이 고친다.

### 3-4. 낙폭 판정 분모를 예산 기준으로 (R3-02 판정 변경분)

**무엇.** `dd_budget = (peak − eq) / min(peak, budget)` 을 계산해 계좌 기준 낙폭과 둘 중 큰 값으로 정지를 판정한다. 표시만 하는 부분은 §2-1 에 합쳤고, 여기는 판정 변경만 다룬다.

**어디서.** LEAN 의 `is_trailing` 같은 기준 선택 ([LEAN](https://www.quantconnect.com/docs/v2/writing-algorithms/algorithm-framework/risk-management/supported-models)), Freqtrade `MaxDrawdown` 의 `calculation_mode`(ratios/equity) ([Freqtrade](https://www.freqtrade.io/en/stable/plugins/)). 두 시스템 모두 '예산 대비 분모' 를 구현하지는 않았다.

**우리 지금.** 대상 자산(`equity()` = 총평가 − 대상 밖 보유) 기준(`alloc_runner.py:652`, `alloc_state.py:118`). 예산 ≥ 자산이면 문제없고, 예산 < 자산 구간(입금 뒤 예산 올리기 전, 예산을 일부러 낮춤)에만 해당한다.

**붙인다면.** §2-1 이 끝난 뒤 `check_drawdown` 에 넣는다. 코드 변경 없는 저비용 대안은 USER_GUIDE 증액 순서에 '예산 변경을 입금과 같은 날 먼저' 를 보강하는 것이다.

**주의.** 사용자가 정한 '15%' 의 정의가 바뀐다. 더 엄격해지는 방향이라 정지 빈도가 늘 수 있다. 고점 시점 예산을 저장할지 정의가 필요하다. 입출금 보정과 얽혀 있어 단독으로는 의미가 약하다.

## 4. 3등급: 참고·나중

근거가 약하거나(출처 미검증), 다른 항목에 의존하거나, 효과가 작다.

### 4-1. 과적합 통계 묶음: DSR·PBO·SPA/Holm (R5-01, R5-02, R5-03)

**무엇.** 후보 45개의 일별 순수익 행렬(T×45)을 보관한다. 그 위에서 세 가지를 계산한다. (1) DSR: 기간당 산술 샤프, 왜도·첨도, 시행 수 N 을 10~135 민감도와 군집 유효 N 으로. (2) PBO: CSCV S=16, 결정일 오프셋 21개를 열로 넣는 변형. (3) 균등 4종 대비 SPA/StepM 과 Holm 보정 p 값(변동성 맞춤 수익, 레버리지 없이 현금 섞기). 정지 블록 부트스트랩은 §2-5 와 같이 쓴다.

**어디서.** DSR 원 논문 ([Bailey·López de Prado, SSRN 2460551](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2460551); 구현 해설 [MQL5](https://www.mql5.com/en/articles/24150)), PBO ([Bailey 외, SSRN 2326253](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2326253), [pypbo](https://github.com/esvhd/pypbo)), [arch SPA](https://arch.readthedocs.io/en/latest/multiple-comparison/generated/arch.bootstrap.SPA.html).

**우리 지금.** 없음. `research_allocation.py:397-407` `metrics()` 의 샤프는 cagr/vol 이라 DSR 입력이 아니다. 45개 격자는 빌더 쪽에서 돌렸고 스크립트를 보관하지 않아 행렬이 없다(research-log §3 의 2026-11-20 늘 투자 격자 항목). 균등 4종 대비 위험 대비 비교는 같은 항목에 수치로 이미 있다.

**붙인다면.** 격자 재현(사전 지정 목록 재구성)이 먼저다. 그다음 `--returns-out` 과 `scripts/research_overfit.py`(numpy/scipy, arch 의존성 없이) + pytest.

**주의.** 월 1회 결정·13.75년이라 PBO 조각당 결정 횟수가 적다. 45개는 서로 다른 가족이라 CSCV 가정이 약하다. SPA 는 '위험을 더 진 만큼 번 것' 이라는 11/20 결론을 다시 확인할 가능성이 크다. 결과는 판정이 아니라 고지용이다. rotation 실전 전환 판단 전에 하면 정직성이 올라가지만, 결정을 뒤집을 근거로 쓰지 않는다.

### 4-2. 뉴스 스탠스 일별 반사실·플라시보 평가 (R6-03) - 인용 수치 미검증

**무엇.** 오프라인 스크립트가 `logs/news/stance-*.jsonl` 과 종가로 '그날 스탠스를 반영했을 비중' 과 기본 비중의 일별 틸트 손익(bp)을 계산한다. 스탠스 날짜를 섞거나 지연시킨 가짜 틸트와 비교해 순열 p 값을 낸다. 판정 규칙(최소 거래일 60 등, 평균 > 0·부트스트랩 하한, news_enabled 유지·한도 조정 기준, 추가 회전율)을 실행 전에 사전 등록한다.

**어디서.** LLM 뉴스 신호의 샤프가 해마다 하락했다는 보고 ([Lopez-Lira & Tang](https://arxiv.org/html/2304.07619v6)), 실시간 스트리밍 평가 ([LiveTradeBench](https://arxiv.org/html/2511.03628v1)), ETF 틸트 효과가 한 사이클에 집중되고 보정 뒤 유의하지 않다는 보고 ([arXiv 2606.08283](https://arxiv.org/html/2606.08283v1)). 세 출처의 수치는 검색 요약이고 검증하지 못했다. 다만 '포워드 전용 + 사전 등록' 메커니즘은 이 저장소의 관례 그대로다.

**우리 지금.** 일부. stance 줄은 재조정 때만 남는다(`alloc_runner.py:905-917`). 월말 rotation 이면 4주에 표본이 1~2건이다. 이력은 쓸 때마다 남는다(`runtime/news_stance.py:390-411`). 평가 스크립트는 없다(스펙 `2026-10-22-news-stance-design.md:270-274` 의 4주 뒤 과제).

**붙인다면.** `scripts/research_news_stance.py` (실행 기록이 있으면 `--rerun` 없이 거부). 라이브 경로는 바꾸지 않는다.

**주의.** 일별 반사실 손익은 정수 주식·폭 5%p 때문에 실제 손익과 다른 양이다. 4종으로는 검정력이 부족할 수 있으니 '증거 없음' 결론을 미리 정해 둔다. 출처 등급은 3등급이지만 4주 평가 시점이 다가오므로 3등급 안에서 가장 먼저 볼 만하다.

### 4-3. 입출금 중립 성과(TWR)·추적 오차 보고 (R3-05, R5-05)

**무엇.** §2-1 의 `flow` 줄로 일별 자산에서 외부 흐름을 빼 TWR 을 보고서에서 계산한다. 이론 목표 비중 × 다음 날 종가 수익률과 계좌 일 수익률의 차이(추적 오차)를 누적 표시한다. 종목별 기여(나스닥 의존 검증용)는 보유 수량 × 일봉 수익으로 계산한다.

**어디서.** Portfolio Performance 의 성과 중립 이체 ([문서](https://help.portfolio-performance.info/en/reference/view/reports/performance/calculation/)). R5-05 가 인용한 CUSUM 글은 열람하지 못해 미검증이다.

**우리 지금.** 없음(`alloc_report.py`·`alloc_state.py` 에 nav/units/TWR/기여 없음, 일일 자산은 `alloc_runner.py:1157-1162`).

**붙인다면.** 상태 파일 스키마는 바꾸지 않고 보고서에서만 계산한다. CUSUM·임계 알림은 넣지 않는다(월 1회 결정이라 쇠퇴 검정력이 없음).

**주의.** §2-1 이 정확해야 한다. 100만원 규모에서는 정수 주식 반올림이 추적 오차의 대부분이다.

### 4-4. KRX 장 달력 (R4-05) - 출처 미검증

**무엇.** `session_for(date) -> (is_session, open, close)` 도우미 하나를 둔다. 실전은 KIS 휴장일 API 를 1순위로 두고 달력과 다르면 알린다. 모의는 달력만 쓴다. 하드코딩 장 시간 세 곳을 대체하고, 달력을 믿을 수 있게 된 뒤 '오래됨 7일' 검사를 '마지막 봉 = 직전 세션' 으로 조인다.

**어디서.** exchange_calendars 의 XKRX 가 휴장일·연초 개장 지연·수능일 오프셋을 담는다는 노트 기록이 있다 ([exchange_calendars](https://github.com/gerrymanoim/exchange_calendars)). 오프셋 값과 2026 갱신 여부는 검증하지 못했다.

**우리 지금.** 일부. `is_trading_day` 는 평일 검사(`main.py:334`), `is_market_open` 은 09:00~15:30 상수(`main.py:367`, 상수 `main.py:97-98`)다. 휴장일은 KIS `chk-holiday` 를 쓰는데 실전 전용이다(`data_fetcher.py:1085-1105`). `STALE_DAYS=7`(`alloc_runner.py:689`).

**붙인다면.** 새 의존성 대신 한 모듈에 손으로 관리하는 작은 표(휴장일·수능일·연초)를 두는 안이 더 가볍다. 라이브러리를 쓰면 pandas 2.x·numpy 2.x 호환을 확인하고 `constraints.txt` 에 고정한다.

**주의.** 달력이 틀리면 지금 동작으로 돌아가야 하고, 매매를 막으면 안 된다. 수능일에 15:10 을 옮길지는 사용자 결정이다(지금 유지가 안전한 기본).

### 4-5. 오프셋 합의도 진단 (R1-03)

**무엇.** 지난 21거래일 각각을 결정일로 가정한 상위 2 선택의 득표율(종목별 0~100%)과 1~3위 blend 격차를 plan 기록과 보고서에 남긴다. 비중은 바꾸지 않는다.

**어디서.** Newfound 의 오프셋 전수 계산 방법을 파생했다 ([Newfound 2018](https://blog.thinknewfound.com/2018/01/quantifying-timing-luck/)).

**우리 지금.** 일부. `RotationPick`(`allocation.py:174`)이 momentum·rank·previous 를 가지고, plan 에 rank 를 남긴다(`alloc_runner.py:740-754`). 득표율·격차는 없다.

**붙인다면.** `allocation.py` 에 `rotation_agreement(closes)` 별도 순수 함수, Plan 필드, `alloc_report.py` 절. §3-1 연구와 계산이 같아 재사용된다.

**주의.** 해석 기준(예: 60% 미만이면 경계)을 정해야 한다. 실전이 rotation 으로 바뀌기 전에는 쓸 곳이 적다.

### 4-6. ETF NAV·괴리율 기록 (R2-02)

**무엇.** 계획 단계 시세 수집 때 ETF 현재가 API 로 NAV·괴리율(bps)을 읽어 재조정 기록에 남긴다. 괴리 가드(한도 초과 종목 건너뜀)는 실제 분포를 본 뒤 설정으로만 켠다.

**어디서.** KIS 공식 샘플의 `etfetn` 폴더(ETF/ETN 현재가·NAV 비교추이) ([etfetn](https://github.com/koreainvestment/open-trading-api/tree/main/examples_llm/etfetn)). KRX LP 괴리율 기준(국내 2%·해외 5%)은 1차 확인하지 못했다 ([KRX LP](https://global.krx.co.kr/contents/GLB/06/0605/0605010102/GLB0605010102.jsp)).

**우리 지금.** 없음(검사는 스프레드뿐: `alloc_runner.py:65`, `:395`, `:888`).

**붙인다면.** `data_fetcher.py` 에 `get_etf_nav(code)`(실패 시 None), 호출은 계획 단계 시세 수집부(`:882-891`).

**주의.** NAV 가 실시간 iNAV 인지 전일 기준인지, 필드명, 모의 지원 여부를 모른다. 해외 기초 ETF 는 국내 장중 기초 지수가 닫혀 있어 늘 어긋나 보이므로 가드를 빡빡하게 두면 정상 재조정을 막는다('늘 투자' 와 긴장). §2-3 표본 이후에 본다.

### 4-7. 디스코드 알림 소리 등급 (R4-07)

**무엇.** 비중요 범주(order·plan)는 웹후크 `flags=4096`(SUPPRESS_NOTIFICATIONS)으로 조용히 보내고, error·kill_switch 만 소리 나게 한다. 아침 계획 미리보기는 이미 있으니 조용히 보내기만 하면 된다.

**어디서.** Freqtrade `notification_settings` 의 범주별 on/silent/off ([Freqtrade Telegram](https://www.freqtrade.io/en/stable/telegram-usage/)), 웹후크 flags ([Discord](https://docs.discord.com/developers/resources/webhook)).

**우리 지금.** 일부. 페이로드에 flags 가 없다(`notify.py:185`). 아침 계획 이벤트는 `alloc_runner.py:778-781` 에 있다.

**붙인다면.** 범주 설정 대신 단순 규칙(error·kill_switch 만 소리)으로 둔다. 설정으로 만들려면 `docs/Architecture.md` §12 절차를 따른다.

**주의.** 효과가 작다. 명령 채널(텔레그램형 /pause 등)은 가져오지 않는다(§6).

### 4-8. 외부 데드맨 핑 (R4-02) - 사용자가 고를 대안

**무엇.** `.env` 의 비밀 URL 이 있을 때만(기본 꺼짐) 세션 시작에 `/start`, `close_of_day` 끝에 성공, 오류·정지로 끝나면 `/fail` 을 보낸다. 휴장일은 세션이 '휴장' 성공 핑을 보낸다. 체크는 평일 15:35 cron + grace 약 20분이다.

**어디서.** healthchecks.io 의 cron 일정·grace·Late/Down 알림 ([docs](https://healthchecks.io/docs/)).

**우리 지금.** 없음(디스코드만, `notify.py:185`).

**붙인다면.** `notify.py` 옆에 얇은 핑 함수(짧은 타임아웃, 실패 무시), `main.run_session`·`close_of_day` 에서 호출.

**주의.** PC 나 프로세스가 죽은 날을 알릴 유일한 수단이다. 대신 외부 제3자 서비스로 데이터를 보낸다(본문에 계좌·자산을 넣지 않고, URL 은 마스킹). Wi-Fi·배터리로 끊긴 날도 울려서, 그것을 사용자 환경 문제로 보는 선호와 약하게 부딪힌다. 막는 기능이 아니라 알리는 기능이고, 채택은 사용자 결정이다. 무료 플랜 한도는 읽지 않았다.

### 4-9. 세션 주문 횟수 상한·가격 이탈 검사 (R3-03)

**무엇.** (b) `RoundTrader` 에 세션당 주문 수 상한(대상 수 × 조각 수 + 여유)을 두고, 넘으면 그날 추가 주문을 중단하고 알린다. 나눠 사기 루프 버그에 대한 마지막 방어선이다. (a) 주문가가 당일 계획 종가 대비 ±10% 밖이면 매수만 막고 매도는 알린다.

**어디서.** NautilusTrader RiskEngine 의 notional 한도·제출 빈도 제한·`OrderDenied` ([Nautilus execution](https://nautilustrader.io/docs/latest/concepts/execution/)). 기준가 대비 collar 는 거래소·브로커의 일반 개념이고 Nautilus 의 가격 검사는 정밀도 검사다.

**우리 지금.** 일부. 스프레드·호가 없음 검사(`alloc_runner.py:395-399`), 1회 상한·총 매매 한도(`_apply_caps`, `:1101`). 횟수 상한과 가격 이탈 검사는 없다.

**붙인다면.** `_place_round` 호가 검사 옆 + `RoundTrader` 카운터. (a) 는 `_place_round` 가 계획 종가를 받도록 시그니처를 바꿔야 한다.

**주의.** ±10% 는 근거 없는 제안값이다. KIS·KRX 가 가격제한 ±30% 와 호가 단위를 이미 강제한다. 위험을 줄이는 매도는 막지 않는다(낙폭 청산 계약).

### 4-10. 호가 잔량 기록 (R2-03)

**무엇.** `Quote` 에 최우선 잔량(ask_qty·bid_qty)을 선택 필드로 추가해 order 기록에 남기고, 미체결 사유 분석에만 쓴다. 라운드 수량 상한(잔량의 k배)은 실측으로 필요성이 보일 때만 둔다.

**어디서.** NautilusTrader 의 own order book(공개 호가에서 내 주문을 빼고 보기) ([Nautilus execution](https://nautilustrader.io/docs/latest/concepts/execution/)).

**우리 지금.** 파싱만 하고 버린다. `data_fetcher.py:776-797` 이 10단계 잔량을 파싱하지만 `KisAllocBroker.quote`(`alloc_runner.py:1370-1374`)는 1단계 가격만 `Quote`(`:89`)에 넘긴다.

**붙인다면.** `Quote` 필드와 order 기록. 추가 KIS 호출은 없다.

**주의.** 대상 4종은 대형 ETF 라 1000만원 예산에서도 잘 걸리지 않을 것이다. 상한을 걸면 `REORDER_MAX` 안에 못 채워 '그날 다 삼' 이 깨질 수 있다.

### 4-11. 잔량 시간외 종가 경로 (R2-05 경로 B) - 실측 뒤 대안

**무엇.** 15:18 까지 못 채운 잔량만 15:30 이후 장후 시간외 종가(ORD_DVSN 06)로 접수해 15:40~16:00 에 당일 종가로 체결을 시도한다. 결과는 마감 뒤 체결 조회로 확정한다.

**어디서.** KRX 시간외 종가매매(대상에 ETF 포함) ([KRX trading system](https://global.krx.co.kr/contents/GLB/06/0605/0605010101/GLB0605010101T1.jsp)). 주문구분 코드표는 저장소의 KIS 샘플 사본 docstring 에서만 확인했다.

**우리 지금.** 없음(`order_executor.py:25-26` 00/01 만, 마감 `EXEC_DEADLINE` 15:18).

**붙인다면.** `KisAllocBroker.place` 에 주문 유형 인자, 마감 뒤 잔량 단계. 세션이 15:30 뒤까지 살아 있어야 하고, 체결 대조 시각·상태 파일·다음 날 보유 대조가 바뀐다.

**주의.** §2-3 으로 이월 잔량의 기회 비용이 실제로 큰 것을 먼저 보여야 한다. KIS 가 ETF 에 06 을 받는지, 모의 지원 여부, 시간외 ETF 체결 확률을 모른다. 모의 확인(order_smoke 류)은 사용자 지시가 있어야 한다. 경로 A(조건부지정가 02 를 취소하지 않고 15:20 시장가 전환)는 취소·잔고 대조·두 배 주문 방지 계약과 충돌해 뺐다.

### 4-12. 세후 모형 옵션 (R3-07) - 연구·보고용, 세무 조언 아님

**무엇.** 종목 분류표(069500 = 국내 주식형, 매매차익 비과세 / 나머지 3종 = 기타 ETF)를 둔다. 시뮬레이션에서 기타 ETF 매도 시 평균단가 기준 실현차익 × 15.4% 를 보수적 상한으로 차감하고, 손실 상계는 하지 않는다. 출력은 세전·세후 CAGR 차이와 교체당 세금이다. 계좌 유형은 일반 위탁(과세) 계좌로 가정한다. ISA·연금저축·IRP 경로(과세 이연·분리과세 등)는 조사하지 않았다.

**어디서.** 국내 주식형 ETF 매매차익 비과세, 기타 ETF 는 실제 차익과 과세표준기준가 증가분 중 작은 금액에 15.4% ([KB자산운용](https://kbam.co.kr/insights/guide/etf-tax-guide-domestic-vs-other-types), [세계일보](https://segye.com/newsView/20260614509302)). 원문 페이지는 직접 확인하지 못했고, 국세청 원문도 미확인이다.

**우리 지금.** 일부. `research_overnight.py:8,35,82-94` 에 15.4% 세금 모형이 있다(오버나잇 전용). `research_allocation.py` 와 `alloc_report` 에는 없다.

**붙인다면.** `research_overnight.py` 로직을 재사용해 `research_allocation.py` 비용 모형 옆 옵션으로 둔다. `strategies/allocation.py` 는 건드리지 않는다.

**주의.** 과세표준기준가 데이터가 없어 상한 근사다. 세법 개정 여부는 시행 연도 기준으로 다시 확인한다. 원천징수는 잔고에 반영되므로 §2-1 잔차에 섞일 수 있다.

### 4-13. 티어시트 지표 (R5-07)

**무엇.** Calmar, Ulcer(`sqrt(mean(dd²))`), 최장 수면 아래 일수, 롤링 252일 최솟값, 최악 월·연도를 계산한다.

**어디서.** [QuantStats](https://github.com/ranaroussi/quantstats) 의 해당 함수들.

**우리 지금.** 없음(`research_allocation.py:397-407` 은 cagr/vol/mdd/sharpe 만).

**붙인다면.** 기존 `metrics()` 는 그대로 두고 `extra_metrics()` 를 따로 둔다(pick·워크포워드·테스트 영향 방지). 의존성 없이 pandas 로 구현한다. 사용자 고지에는 수면 아래 기간 하나면 충분하다.

**주의.** 결정일 오프셋별 분포로 보고해야 의미가 있다.

### 4-14. 스탠스 메타데이터 기록 (R6-02) - 출처 미검증

**무엇.** 이력 줄(`stance-날짜.jsonl`)의 stance 옆에 meta 를 둔다. 담을 것은 `/news` 가 CLI 플래그로 넘기는 model_id, `news.md` sha256, 실제로 텍스트가 있으면 기사 본문 해시다. 평가 때 모델·프롬프트 경계로 표본을 나눈다.

**어디서.** 모델 릴리스 날짜로 구간을 나누라는 권고 ([arXiv 2512.23847](https://arxiv.org/html/2512.23847v1)), ai-hedge-fund 의 해시 체인 장부 ([README](https://github.com/virattt/ai-hedge-fund)). 둘 다 검증하지 못했다.

**우리 지금.** 없음(`runtime/news_stance.py:390-411` 은 saved_at + stance, `Stance` 는 `extra=forbid`(`news.py:170`)).

**붙인다면.** `Stance` 스키마는 바꾸지 않고 이력 줄에만 둔다. `_stance_note`(`alloc_runner.py:1073`)는 created_at/saved_at 만 실어 이력과 조인한다.

**주의.** 모델이 자기 이름을 정확히 쓴다는 보장이 없어 호출 쪽에서 넣는다. 작업은 작고 §4-2 평가의 재료가 된다.

### 4-15. 시장 확인 게이트 (R6-05)

**무엇.** 요인 → 대리 ETF 매핑(us_market → 143850·133690, korea → 069500)으로 사건 first_seen 이후 종가 변화를 계산한다. high 이상인데 움직임이 전혀 없으면 severity 를 한 단계 낮춘다. 낮추는 방향만 둔다.

**어디서.** FreqAI 의 Dissimilarity Index(분포 밖 입력의 예측을 버림)를 유비로 가져왔다 ([FreqAI](https://www.freqtrade.io/en/stable/freqai-feature-engineering/)). priced-in 검사 자체의 출처는 아니다.

**우리 지금.** 프롬프트에만 있다(`news.md:97,138` 시장 스냅샷). `_stance_use`(`alloc_runner.py:1006`)에는 없다.

**붙인다면.** `strategies/news.py` 순수 함수 + `_stance_use` 에서 일봉을 넘긴다. 실패하면 보정 없이 지금 값.

**주의.** 일봉은 09:10 스탠스보다 늦고 국내 종가는 밤사이 미국·유가 변동을 놓친다. 유가·금리·환율 요인은 대리 자산이 없다. §4-2 데이터로 필요성이 보인 뒤에만 본다.

## 5. 이미 갖춘 것

- **LLM 영향 범위.** 우리 뉴스 스탠스는 LLM 이 등급만 쓰고 비중 숫자는 코드가 정하며, 한도 3개와 실패 = 중립이 있다. FARSIGHT 가 검토한 학술 체계 중 코드가 공개된 7개는 LLM 밖의 손절·포지션 한도가 없었다 ([arXiv 2609.19705](https://arxiv.org/abs/2609.19705)). ai-hedge-fund 의 '확신은 요청하고 위험이 처분한다' 원칙과 같은 구조다 ([limits.py](https://github.com/virattt/ai-hedge-fund/blob/main/hedge_fund/risk/limits.py)).
- **포워드 전용 뉴스 평가.** 지금 뉴스를 지금 읽고 앞으로만 평가하므로 LLM 선행 편향 문제를 구조적으로 피한다 ([arXiv 2512.23847](https://arxiv.org/html/2512.23847v1)의 권고 방향).
- **스프레드 상한.** 0.5% 는 LEAN `SpreadExecutionModel` 의 기본 허용 스프레드와 같은 수준이다 ([LEAN 실행 모델](https://www.quantconnect.com/docs/v2/writing-algorithms/algorithm-framework/execution/supported-models)). 다만 대상 대형 ETF 의 평소 스프레드(1~2틱)보다 훨씬 느슨한 안전 한도라서, 값이 같다는 것이 적정하다는 근거는 아니다. §2-3 의 반 스프레드 실측으로 다시 볼 수 있다. 첫 주문부터 상대 최우선 호가 지정가라 '수동 시작 후 단계 상승' 이 아끼는 몫은 반 스프레드뿐이다.
- **주문 안전 계약.** 결과 불명 주문 확정, 두 배 주문 방지, 잔고 전후 비교는 python-kis 에 없는 수준이다 ([python-kis](https://github.com/Soju06/python-kis)).
- **위험 상태.** 정지 요청 때 매수만 막고 매도는 계속하는 동작은 Nautilus 의 REDUCING 상태에 해당한다. 1회 주문 상한·총 매매 한도는 Nautilus `max_notional_per_order`, pysystemtrade 거래 한도와 같은 역할이다 ([Nautilus execution](https://nautilustrader.io/docs/latest/concepts/execution/), [pysystemtrade production](https://raw.githubusercontent.com/robcarver17/pysystemtrade/master/docs/production.md)).
- **낙폭 정지.** 고점 대비 정지는 LEAN `MaximumDrawdownPercentPortfolio`(trailing)·Freqtrade `MaxDrawdown` 과 같은 계열이다. 우리는 시간제 자동 해제 대신 수동 재개를 고른 것이다(사용자 결정).
- **세션 시작 대조.** 계좌 보유와 봇 기록 대조는 Nautilus 의 시작 재조정과 같은 목적이다(미체결 단계만 빠짐 → §2-4).
- **모멘텀 정의.** 63·126·252일 blend 는 실무 표준인 기간 앙상블이다. 기간을 직전 성과로 고르는 것이 단순 분산보다 낫다는 근거는 약하다 ([Newfound 2019](https://blog.thinknewfound.com/2019/12/timing-trend-model-specification-with-momentum/)).
- **연구 절차.** 결정일 오프셋 운 분석, 사전 등록 판정, 독립 재구현·감사, 비용 민감도, 누설 검사는 Newfound 의 타이밍 운 분석보다 넓다. 빠진 것은 다중검정 보정 통계뿐이다(§4-1).
- **상태 없는 목표 계산.** 목표 비중을 종가만으로 다시 계산하므로 트랑슈 같은 확장도 상태 파일 없이 가능하다.

## 6. 검토했지만 뺀 것

| 후보 | 출처 | 뺀 이유 |
|---|---|---|
| 수동 시작(중간가) 후 상대 호가로 단계 상승 (R2-06) | 일반 집행 패턴 | 대형 ETF 스프레드 1~2틱이라 이득 1~2bp, 30초 낭비·역선택·마감 미완료 위험이 더 큼. §2-3 에서 반 스프레드 비용이 크게 나오면 재검토 |
| 모멘텀 기간 재최적화·12-1 skip-month | Newfound 2019, GEM 글 | 기간 선택 이득의 근거가 약하고 데이터 스누핑 위험. ETF 군의 skip-month 증거를 못 찾음 |
| 매수·보유 완충(순위 히스테리시스) | [NBER w20721](https://www.nber.org/papers/w20721.pdf) | 4종·K=2 라 쓸 순위 여지가 없고, 이전 선택을 상태로 쥐어야 해 재현성이 깨짐. 트랑슈가 같은 휩소를 더 단순하게 줄임 |
| 상위 K 안 역변동성 가중 | [CXO SACEMS](https://www.cxoadvisory.com/volatility-effects/sacems-with-risk-parity/) | 평균 수익이 균등과 같고, 사용자 결정(50% 씩)·`check_weights` 상한 1/K 와 충돌 |
| 연속 노출 조절(Grossman-Zhou·CPPI) | [IDEAS](https://ideas.repec.org/a/bla/mathfi/v3y1993i3p241-276.html) | 정수 주식·비용·이산 시간에서 이득 불확실, '15% 전량 매도' 결정과 충돌 |
| 낙폭 절반 축소 단계 | [ai-hedge-fund limits.py](https://github.com/virattt/ai-hedge-fund/blob/main/hedge_fund/risk/limits.py) | 저장소 하나의 설계라 근거가 약하고 15% 전량 매도·수동 재개 결정과 충돌 |
| 텔레그램식 명령 채널(/pause·/forceexit) | [Freqtrade](https://www.freqtrade.io/en/stable/telegram-usage/) | 인증·공격면이 커짐. 대시보드는 루프백 전용이 의도된 설계 |
| 비밀값 keyring 이전 | [keyring](https://github.com/jaraco/keyring) | `kis_auth`(공식 샘플 의존)·동결된 backtester 사본과 얽혀 범위 대비 이득이 작음 |
| KIS 예약주문 | KIS 샘플 | 다음 거래일 장 시작 집행이라 15:10 목적과 안 맞고, 절전 대응 영역과 겹침 |
| 웹소켓 체결통보로 대기 대체 | KIS ccnl_notice | AES·재연결 복잡도, 'REST만' 구조 변경. 폴링 변형(§2-7)으로 충분 |
| 샤프 쇠퇴 경보·CUSUM/SPRT | MQL5 글(미검증) | 월 1회 결정이라 검정력이 없음(3년 뒤 샤프 표준오차 약 0.66). 추적 오차·예상 범위 띠로 대체 |
| 거래 순서 섞기 몬테카를로 | QuantStats 등 | rotation 은 거래가 적고 낙폭이 동반 하락에 좌우돼 부적합. 블록 부트스트랩(§2-5)으로 대체 |
| KRX 애프터마켓(16:00~20:00) | [Korea Times](https://www.koreatimes.co.kr/economy/20260909/korea-exchange-to-extend-trading-until-8-pm) | ETF·ETN 이 처음부터 제외됨 |
| 조건부지정가로 15:20 시장가 전환 (R2-05 경로 A) | KRX | 취소·잔고 대조·두 배 주문 방지 계약과 직접 충돌, 동시호가 가격 위험 |
| Airflow 식 catchup(놓친 실행 몰아 돌리기) | 개념만 검토 | 재조정은 편차 기반이라 늦은 거래가 불필요. 마감 작업 한 번 따라잡기(§2-2)로 충분 |

## 7. 출처

전략·연구
- Newfound Research, The Luck of the Rebalance Timing (2013): https://blog.thinknewfound.com/2013/08/the-luck-of-the-rebalance-timing/
- Newfound Research, Quantifying Timing Luck (2018): https://blog.thinknewfound.com/2018/01/quantifying-timing-luck/
- Newfound Research, Timing Trend Model Specification with Momentum (2019): https://blog.thinknewfound.com/2019/12/timing-trend-model-specification-with-momentum/
- Keller, Bold Asset Allocation (SSRN 4166845): https://papers.ssrn.com/sol3/papers.cfm?abstract_id=4166845
- CXO Advisory, Keller DAA 요약: https://cxoadvisory.com/?p=31391
- CXO Advisory, SACEMS with Risk Parity: https://www.cxoadvisory.com/volatility-effects/sacems-with-risk-parity/
- NBER w20721 (거래 비용 완화): https://www.nber.org/papers/w20721.pdf
- Kaminski & Lo, When Do Stop-Loss Rules Stop Losses?: https://dspace.mit.edu/bitstream/handle/1721.1/114876/Lo_When%20Do%20Stop-Loss.pdf
- Daniel & Moskowitz, Momentum Crashes (NBER w20439): https://www.nber.org/papers/w20439
- Grossman & Zhou (1993): https://ideas.repec.org/a/bla/mathfi/v3y1993i3p241-276.html
- Bailey & López de Prado, The Deflated Sharpe Ratio: https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2460551
- MQL5, DSR 구현 해설: https://www.mql5.com/en/articles/24150
- Bailey 외, The Probability of Backtest Overfitting: https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2326253
- pypbo: https://github.com/esvhd/pypbo
- arch SPA: https://arch.readthedocs.io/en/latest/multiple-comparison/generated/arch.bootstrap.SPA.html
- arch 시계열 부트스트랩: https://bashtage.github.io/arch/bootstrap/timeseries-bootstraps.html
- QuantStats: https://github.com/ranaroussi/quantstats
- IBKR Quant News, 전략 쇠퇴의 통계적 판별: https://www.interactivebrokers.com/campus/ibkr-quant-news/why-you-cant-tell-if-your-strategy-stopped-working-statistically-speaking/

집행·시장 구조·KIS
- Implementation shortfall (Wikipedia): https://en.wikipedia.org/wiki/Implementation_shortfall
- QuestDB, 주문 수준 IS: https://questdb.com/docs/cookbook/sql/finance/implementation-shortfall-order.md
- LEAN 실행 모델: https://www.quantconnect.com/docs/v2/writing-algorithms/algorithm-framework/execution/supported-models
- KRX 매매 체계(시간외 종가): https://global.krx.co.kr/contents/GLB/06/0605/0605010101/GLB0605010101T1.jsp
- KRX ETF LP: https://global.krx.co.kr/contents/GLB/06/0605/0605010102/GLB0605010102.jsp
- Korea Times, 애프터마켓 시행: https://www.koreatimes.co.kr/economy/20260909/korea-exchange-to-extend-trading-until-8-pm
- KIS open-trading-api etfetn: https://github.com/koreainvestment/open-trading-api/tree/main/examples_llm/etfetn
- KIS open-trading-api 체결통보: https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/ccnl_notice/ccnl_notice.py
- python-kis: https://github.com/Soju06/python-kis

위험·회계·세금
- NautilusTrader Execution: https://nautilustrader.io/docs/latest/concepts/execution/
- NautilusTrader Live: https://nautilustrader.io/docs/latest/concepts/live/
- pysystemtrade production: https://raw.githubusercontent.com/robcarver17/pysystemtrade/master/docs/production.md
- LEAN 위험 모델: https://www.quantconnect.com/docs/v2/writing-algorithms/algorithm-framework/risk-management/supported-models
- Freqtrade plugins (protections): https://www.freqtrade.io/en/stable/plugins/
- Portfolio Performance 성과 계산: https://help.portfolio-performance.info/en/reference/view/reports/performance/calculation/
- KB자산운용 ETF 세금 가이드: https://kbam.co.kr/insights/guide/etf-tax-guide-domestic-vs-other-types
- 세계일보 2026-06-14: https://segye.com/newsView/20260614509302

운영·데이터
- APScheduler 3.x: https://apscheduler.readthedocs.io/en/3.x/userguide.html
- healthchecks.io: https://healthchecks.io/docs/
- Prometheus Alertmanager: https://prometheus.io/docs/alerting/latest/alertmanager/
- Freqtrade Telegram: https://www.freqtrade.io/en/stable/telegram-usage/
- Discord webhook: https://docs.discord.com/developers/resources/webhook
- pysystemtrade manual_price_checker: https://github.com/robcarver17/pysystemtrade/blob/master/sysdata/tools/manual_price_checker.py
- pysystemtrade merge_data_keeping_past_data: https://github.com/robcarver17/pysystemtrade/blob/master/syscore/pandas/merge_data_keeping_past_data.py
- exchange_calendars: https://github.com/gerrymanoim/exchange_calendars
- keyring: https://github.com/jaraco/keyring

LLM 매매
- FARSIGHT (arXiv 2609.19705): https://arxiv.org/abs/2609.19705
- ai-hedge-fund: https://github.com/virattt/ai-hedge-fund (limits.py, validation.py)
- Lopez-Lira & Tang (arXiv 2304.07619): https://arxiv.org/html/2304.07619v6
- Lookahead LAP (arXiv 2512.23847): https://arxiv.org/html/2512.23847v1
- LiveTradeBench (arXiv 2511.03628): https://arxiv.org/html/2511.03628v1
- LLM 거시 ETF 틸트 (arXiv 2606.08283): https://arxiv.org/html/2606.08283v1
- FreqAI feature engineering: https://www.freqtrade.io/en/stable/freqai-feature-engineering/

조사 노트 원본: `logs/research/benchmark-survey-2026-11-27/notes/R1.md`~`R6.md`.
