"""대시보드 API 요청/응답 스키마 (Pydantic v2)"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StrictBool


class SettingsModel(BaseModel):
    """운영 설정 전체 (GET/PUT /api/settings, 상태 응답에 포함).

    BotSettings.to_dict() 와 같은 필드이며 모르는 필드는 거부한다(extra="forbid").
    저장 시 BotSettings 가 계좌 프로필 규칙으로 다시 검증한다(실전 max_order_amount 0 불가 등).
    """

    model_config = ConfigDict(extra="forbid")

    watchlist: Dict[str, str] = Field(description="{종목코드: 종목명}")
    pairs: Dict[str, str] = Field(default_factory=dict, description="{종목코드: 짝(반대 방향) 종목코드}")
    rsi_buy_threshold: float
    min_order_interval_sec: int
    max_buys_per_stock_per_day: int
    max_position_pct: float
    kill_switch_loss_pct: float = Field(description="양수 %, 3.0 이면 -3% 에서 발동")
    trade_reviewer: Literal["off", "local"]
    review_cooldown_sec: int
    strategy: Literal["scalp", "swing_rsi", "alloc"] = "scalp"
    scalp_mode: Literal["momentum", "reversion"] = "momentum"
    scalp_order_amount: int = 1_000_000
    scalp_take_profit_pct: float = 0.25
    scalp_stop_loss_pct: float = 0.15
    scalp_trailing_pct: float = 0.10
    scalp_max_hold_sec: int = 300
    scalp_max_trades_per_day: int = 30
    scalp_breakout_sec: int = 60
    scalp_trend_sec: int = 900
    scalp_min_imbalance: float = 1.0
    scalp_cooldown_sec: int = 15
    scalp_max_spread_pct: float = 0.04  # BotSettings 기본값과 같게 (2026-10-07 0.1→0.04)
    scalp_min_tp_ticks: int = 3
    scalp_min_sl_ticks: int = 2
    scalp_trend_hold: bool = True
    scalp_breakout_min_ticks: int = 2  # 돌파 폭 하한(호가 칸)
    scalp_min_range_ticks: int = 0  # 돌파 구간 고저폭 하한(칸, 0=끔)
    scalp_max_chase_pct: float = 0.1  # 추세선 대비 이격 상한(%, 0=끔)
    scalp_fast_sec: int = 10
    scalp_slow_sec: int = 60
    scalp_window_sec: int = 120
    scalp_reversion_z: float = 2.0
    scalp_trail_activate_pct: float = 0.10
    scalp_trend_hold_mult: float = 6.0
    scalp_max_consecutive_losses: int = 3  # 0=끔
    scalp_pause_after_losses_sec: int = 600
    scalp_no_entry_after: str = "15:10"  # HH:MM
    scalp_regime_day_pct: float = 1.0  # 스테이지 1 일간 하락 기준(%, 0=끔)
    scalp_regime_hour_pct: float = 0.5  # 스테이지 1 시간 하락 기준(%, 0=끔)
    scalp_regime_exit: bool = True  # 하락 국면 진입 시 손실 보유분 청산
    scalp_regime_ref: str = "069500"  # 시장 기준 종목 (빈 값 = 없음)
    scalp_stance: bool = False  # 시장 스탠스 (기준 종목 전일 대비 등급으로 1회 매수 금액 조절·급락일 신규 매수 중지)
    scalp_max_tick_pct: float = 0.08  # 호가 1칸 비용 상한(%, 0=끔)
    scalp_vol_window_min: int = 0  # 변동성 폭 기간(분, 0=끔)
    scalp_vol_tp_mult: float = 3.0
    scalp_vol_sl_mult: float = 2.0
    scalp_vol_trail_mult: float = 1.0
    scalp_max_adds: int = 0
    scalp_add_trigger_pct: float = 0.15
    scalp_add_ratio: float = 0.5
    scalp_max_position_amount: int = 0
    scalp_commission_pct: float = 0.015
    scalp_sell_tax_pct: float = 0.0
    max_order_amount: int = 0  # 1회 주문 상한(원), 0 = 제한 없음 (실전은 0 불가)
    daily_loss_limit: int = 0  # 하루 손실 한도(원), 0 = 끔
    shadow_presets: bool = True  # 섀도(가상) 매매로 프리셋 비교 기록
    # 자산배분 (strategy=alloc)
    alloc_assets: str = "069500,143850,133690,132030"  # 위험자산 코드 (쉼표)
    alloc_cash_code: str = ""  # 현금 ETF (빈 값 = 예수금)
    alloc_signal: Literal["ma120", "composite", "rotation"] = "ma120"
    alloc_vol_target_pct: float = 12.0
    alloc_cov_days: int = 20
    alloc_band_pct: float = 5.0
    alloc_exec_time: str = "15:10"
    alloc_budget: int = 1_000_000  # 실전 최대치 .env ALLOC_MAX_BUDGET, 올릴 때 '예산 변경'
    alloc_max_order_amount: int = 300_000  # 실전 ≤ MAX_ORDER_AMOUNT, 올릴 때 '상한 변경'
    alloc_max_trade_pct: float = 100.0
    alloc_max_drawdown_pct: float = 15.0
    alloc_dry_run: bool = True
    # 오버나잇 (strategy=scalp 에 붙음 - 15:12~15:18 남은 현금으로 사서 다음 세션 시작 때 판다)
    overnight_enabled: bool = False  # 실전은 켤 때 '오버나잇 켜기', 다음 봇 시작부터
    overnight_codes: str = "102110"  # 쉼표 1~3개, 관심종목과 겹치면 안 됨 (102110 = TIGER 200)
    overnight_budget: int = 1_000_000  # 실전 최대치 .env OVERNIGHT_MAX_BUDGET, 올릴 때 '예산 변경'
    overnight_max_drawdown_pct: float = 15.0  # 5~30, 넘으면 오버나잇 매수 중지 → '재개'
    overnight_dry_run: bool = True
    # 뉴스 스탠스 (자산배분 전용 - 15:10 재조정에 반영. 초단타는 시장 스탠스 scalp_stance)
    news_enabled: bool = True  # 끄면 스탠스를 읽지 않고 지금 전략 그대로
    news_auto: bool = False  # 평일 아침 대시보드가 Claude Code 로 /news --scheduled 실행 (news_enabled 도 켜져 있어야)
    news_tilt_max_pct: float = 10.0  # 0~20, 실전은 올릴 때 '스탠스 한도 변경'
    news_sat_each_pct: float = 5.0  # 0~20, 합계 상한 이하
    news_sat_max_pct: float = 10.0  # 0~20


class SettingsUpdateRequest(SettingsModel):
    """설정 저장 요청 (PUT /api/settings) - 설정 전체 + 실전 상한 인상 확인 문구."""

    confirm: Optional[str] = Field(default=None, description="실전 확인 문구 (여러 개는 쉼표): 상한 인상 '상한 변경', "
                                                             "자산배분·오버나잇 예산 인상 '예산 변경', 자산배분 전환 "
                                                             "'자산배분 전환', 추세 순환 전환 '순환 전환', 오버나잇 켜기 '오버나잇 켜기', "
                                                             "뉴스 스탠스 한도 인상 '스탠스 한도 변경'")


class UniverseResponse(BaseModel):
    """관심종목 후보 ETF 목록 응답 (GET /api/universe, KIS 호출 없음)."""

    items: List[Dict[str, Any]]  # {code, name, category, note}
    verified: str
    max_watchlist: int


class UniverseQuotesResponse(BaseModel):
    """후보 ETF 시세 응답 (GET /api/universe/quotes, 버튼을 누를 때만 KIS 조회, 60초 캐시)."""

    quotes: Dict[str, Dict[str, Any]]  # {code: {price, change_rate, trade_value, volume}}
    fetched_at: str


class PresetModel(BaseModel):
    """설정 프리셋 하나 - values 는 전략 파라미터만 담고 돈의 크기(상한·금액·비중)는 담지 않는다."""

    key: str
    label: str
    summary: str
    inspired_by: str
    values: Dict[str, Any]


class PresetsResponse(BaseModel):
    """설정 프리셋 목록 응답 (GET /api/presets). 적용은 PUT /api/settings 로 한다."""

    presets: List[PresetModel]
    current: Optional[str] = None  # 현재 저장된 설정과 똑같은 프리셋 (없으면 사용자 정의)


class SettingsResponse(BaseModel):
    """설정 조회·저장 응답. restart_required 는 봇 재시작 후에 적용되는 항목이 바뀌었는지."""

    settings: SettingsModel
    restart_required: bool = False


class StartRequest(BaseModel):
    """봇 시작 요청 (POST /api/bot/start) - 실전은 confirm='실전 시작' 필요."""

    confirm: Optional[str] = Field(default=None, description="실전 모드 시작 시 '실전 시작' 입력 필요")


class KillSwitchRequest(BaseModel):
    """수동 킬 스위치 요청 (POST /api/kill-switch) - confirm='전량매도' 필요."""

    confirm: str = Field(description="'전량매도' 입력 필요")


class AllocResumeRequest(BaseModel):
    """자산배분 낙폭 정지 풀기 요청 (POST /api/alloc/resume) - confirm='재개' 필요."""

    confirm: str = Field(description="'재개' 입력 필요")


class AllocResponse(BaseModel):
    """자산배분 현황 (GET /api/alloc) - alloc 은 BOT_STATE 스냅샷, state 는 상태 파일(고점·정지·마지막 재조정)."""

    alloc: Dict[str, Any]
    state: Dict[str, Any]


class OvernightResumeRequest(BaseModel):
    """오버나잇 낙폭 정지 풀기 요청 (POST /api/overnight/resume) - confirm='재개' 필요."""

    confirm: str = Field(description="'재개' 입력 필요")


class OvernightResponse(BaseModel):
    """오버나잇 현황 (GET /api/overnight) - overnight 는 BOT_STATE 스냅샷, state 는 상태 파일(보유 기록·누적·고점·정지)."""

    overnight: Dict[str, Any]
    state: Dict[str, Any]


class NewsOverrideRequest(BaseModel):
    """뉴스 스탠스 오늘 끄기/다시 켜기 요청 (POST /api/news/override) - 확인 문구 없음(끄면 기본 전략으로 돌아간다)."""

    model_config = ConfigDict(extra="forbid")

    disabled: StrictBool = Field(description="True 면 오늘 이 계좌의 뉴스 스탠스를 끄고, False 면 다시 켠다")


class NewsAutoModel(BaseModel):
    """뉴스 자동 분석 현황 (`NewsResponse.auto`) - 실행기가 읽기만 해서 만든 한 시점의 판단.

    state 는 off/waiting/running/done/failed/idle, state_label 은 그 한글 이름, 시각은 서울 ISO 문자열이다.
    enabled 는 설정 `news_auto` 와 `news_enabled` 의 AND 이다.
    """

    enabled: bool
    state: str
    state_label: str
    attempts: int
    max_attempts: int
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    message: str


class NewsResponse(BaseModel):
    """뉴스 스탠스 현황 (GET /api/news) - 스탠스 파일·끄기 상태·계좌 설정을 읽은 결과. KIS 호출 없음.

    stance 는 검증된 스탠스 전체(없으면 None), alloc 은 자산배분 요인 세기 G - 요인(`labels.factors` 키) → 세기(-2.5~+2.5)이고
    적용 중이거나 꺼진 상태에서 파일이 정상일 때만 채워진다. 뉴스 스탠스는 자산배분 전용이다(초단타는 2026-10-29 부터 시장 스탠스).
    preview 는 오늘 자산배분 계획이 있을 때 '지금 스탠스라면' 비중 변화 한 줄(적용 여부와 무관 - 화면이 '적용 안 됨'을 붙인다).
    """

    status: str
    reason: str
    status_label: str
    enabled: bool
    override: bool
    stance: Optional[Dict[str, Any]] = None
    alloc: Dict[str, float]
    preview: Optional[str] = None
    satellites: Dict[str, str]
    labels: Dict[str, Any]
    auto: NewsAutoModel


class ActionResponse(BaseModel):
    """시작·정지·킬 스위치 같은 동작 API 의 결과."""

    ok: bool
    message: str


class StatusResponse(BaseModel):
    """대시보드 상태 응답 (GET /api/status).

    bot 은 BOT_STATE 스냅샷(읽기 전용) - 이벤트는 최신 80건 또는 요청 seq 이후, 자산 추이는 400점 이하 또는
    요청 시각 이후, ``event_seq`` 는 가장 최근 이벤트 seq.
    """

    server_time: str
    env_dv: str
    is_real: bool
    profile: Literal["demo", "real"] = "demo"
    profile_label: str = "모의투자"
    peer_label: str = "실전투자"
    peer_url: str = ""
    max_order_amount: int = 0  # 현재 적용 중인 1회 주문 상한(원), 0 = 제한 없음
    max_order_ceiling: int = 0  # 대시보드에서 설정 가능한 상한의 최대치(원), 0 = 제한 없음
    pairs_effective: Dict[str, str] = Field(default_factory=dict)  # 적용 중인 짝 (명시 + 자동 인버스 짝, 대칭)
    running: bool
    instance_id: str = ""  # 대시보드 서버 실행마다 다른 id (화면의 증분 조회 초기화 판단)
    auth_required: bool
    bot: Dict[str, Any]
    settings: SettingsModel


class AccountResponse(BaseModel):
    """계좌 조회 응답 (GET /api/account, KIS 조회 10초 캐시)."""

    deposit: Dict[str, Any]
    holdings: List[Dict[str, Any]]
    pending: List[Dict[str, Any]]
    pending_ok: bool
    fetched_at: str


class HealthResponse(BaseModel):
    """반대편 대시보드 탭용 최소 상태 (GET /api/health, 토큰 불필요, 계좌 정보 없음)."""

    profile: Literal["demo", "real"]
    label: str
    running: bool
    status: str


class LogsResponse(BaseModel):
    """메모리 로그 버퍼 증분 응답 (GET /api/logs). last_seq 를 다음 요청의 after 로 쓴다."""

    lines: List[Dict[str, Any]]
    last_seq: int


class ReviewsResponse(BaseModel):
    """AI 검토기 최근 판단 기록 응답 (GET /api/reviews, 최신순)."""

    items: List[Dict[str, Any]]


class LogSummaryResponse(BaseModel):
    """로그 파일 분석 요약 응답 (GET /api/log-summary) - runtime.log_analysis.analyze 결과 모양."""

    period: Dict[str, Any]
    log_dir: str
    levels: Dict[str, int]
    error_groups_total: int
    errors: List[Dict[str, Any]]
    api: Dict[str, Dict[str, int]]
    events: Dict[str, int]
    reviews: Dict[str, Dict[str, int]]
    order_fail_samples: List[str]
    suggestions: List[str]


class ShadowResponse(BaseModel):
    """섀도(가상) 매매 비교 (GET /api/shadow) - runtime.shadow_report.shadow_summary 결과 모양."""

    period: Dict[str, Any]
    variants: List[Dict[str, Any]]  # {key, label, trades, win_rate, total_pnl, avg_net_pct, avg_mfe_pct, ...}
    actual: Dict[str, Any]  # 같은 모양의 실제 체결 행
    shadow_days: int


class LogReportResponse(BaseModel):
    """로그 분석 보고서 저장 결과 (POST /api/log-report) - 저장 경로와 저장한 마크다운 본문(이 PC 경로만 줄임)."""

    path: str
    markdown: str
