"""
봇 운영 설정 (대시보드에서 편집, config/bot_settings.json 에 저장 - git 제외 폴더)

적용 시점:
- RESTART_FIELDS(관심종목·검토기·전략)는 다음 봇 시작 시 반영된다.
- 나머지는 실행 중에도 즉시 반영된다 (main 모듈 전역을 갱신, 매 틱마다 읽음).
- 저장 파일에 없는 필드는 기본값으로 채운다 (버전이 올라가도 기존 파일을 그대로 읽음).
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from strategy_builder.strategies.allocation import (
    ALLOC_DEFAULT_SIGNAL, DEFAULT_ASSETS, SIGNAL_MODES, AllocLimits, AllocParams,
)
from strategy_builder.strategies.news import NewsLimits

if TYPE_CHECKING:
    from strategy_builder.strategies import ScalpParams

    from .overnight import OvernightLimits

logger = logging.getLogger(__name__)

# None 이면 프로필 경로 config/bot_settings.<demo|real>.json (테스트는 이 값을 임시 경로로 바꾼다)
DEFAULT_PATH: Optional[Path] = None


def profile_max_order_amount(profile: str) -> int:
    """프로필의 1회 주문 상한 기본값(원, 0 = 제한 없음). profile.max_order_amount 의 지연 import 래퍼.

    Args:
        profile: "demo" 또는 "real".

    Returns:
        실전은 min(10만원, 최대치), 모의는 0.
    """
    from .profile import max_order_amount

    return max_order_amount(profile)  # type: ignore[arg-type]


def _alloc_caps_for(profile: str) -> Dict[str, int]:
    """프로필의 자산배분 예산·1회 주문 상한 기본값 - 기본값(100만·30만)을 .env 최대치 안으로 줄인 값.

    Args:
        profile: "demo" 또는 "real".

    Returns:
        {"alloc_budget": …, "alloc_max_order_amount": …} (모의는 최대치가 없어 기본값 그대로).
    """
    from .profile import alloc_budget_ceiling, order_ceiling

    base = AllocLimits()
    budget_cap = alloc_budget_ceiling(profile)  # type: ignore[arg-type]
    order_cap = order_ceiling(profile)  # type: ignore[arg-type]
    return {"alloc_budget": max(10_000, min(base.budget, budget_cap)) if budget_cap else base.budget,
            "alloc_max_order_amount": max(10_000, min(base.max_order_amount, order_cap)) if order_cap
            else base.max_order_amount}


def _overnight_caps_for(profile: str) -> Dict[str, int]:
    """프로필의 오버나잇 예산 기본값 - 기본값(100만)을 .env 최대치(OVERNIGHT_MAX_BUDGET) 안으로 줄인 값.

    Args:
        profile: "demo" 또는 "real".

    Returns:
        {"overnight_budget": …} (모의는 최대치가 없어 기본값 그대로).
    """
    from .overnight import OvernightLimits
    from .profile import overnight_budget_ceiling

    base = OvernightLimits().budget
    cap = overnight_budget_ceiling(profile)  # type: ignore[arg-type]
    return {"overnight_budget": max(10_000, min(base, cap)) if cap else base}


def resolve_path(path: Optional[Path] = None) -> Path:
    """설정 파일 경로: 명시 경로 > DEFAULT_PATH(테스트용) > 현재 프로필의 config/bot_settings.<env>.json

    Args:
        path: 명시 경로 (None 이면 기본 규칙).

    Returns:
        설정 파일 경로 (존재 여부는 확인하지 않는다).
    """
    from .profile import settings_path

    return Path(path or DEFAULT_PATH or settings_path())

RESTART_FIELDS = ("watchlist", "trade_reviewer", "strategy", "overnight_enabled", "overnight_codes")
STRATEGIES = ("scalp", "swing_rsi", "alloc")

_CODE_RE = re.compile(r"^[0-9A-Z]{6}$")

# BotSettings 필드 → ScalpParams 필드
SCALP_FIELD_MAP = {
    "scalp_mode": "mode",
    "scalp_order_amount": "order_amount",
    "scalp_take_profit_pct": "take_profit_pct",
    "scalp_stop_loss_pct": "stop_loss_pct",
    "scalp_trailing_pct": "trailing_pct",
    "scalp_max_hold_sec": "max_hold_sec",
    "scalp_max_trades_per_day": "max_trades_per_day",
    "scalp_breakout_sec": "breakout_sec",
    "scalp_breakout_min_ticks": "breakout_min_ticks",
    "scalp_min_range_ticks": "min_range_ticks",
    "scalp_max_chase_pct": "max_chase_pct",
    "scalp_fast_sec": "fast_sec",
    "scalp_slow_sec": "slow_sec",
    "scalp_window_sec": "window_sec",
    "scalp_reversion_z": "reversion_z",
    "scalp_trail_activate_pct": "trail_activate_pct",
    "scalp_trend_hold_mult": "trend_hold_mult",
    "scalp_max_consecutive_losses": "max_consecutive_losses",
    "scalp_pause_after_losses_sec": "pause_after_losses_sec",
    "scalp_no_entry_after": "no_entry_after",
    "scalp_trend_sec": "trend_sec",
    "scalp_min_imbalance": "min_imbalance",
    "scalp_cooldown_sec": "cooldown_sec",
    "scalp_max_spread_pct": "max_spread_pct",
    "scalp_min_tp_ticks": "min_tp_ticks",
    "scalp_min_sl_ticks": "min_sl_ticks",
    "scalp_trend_hold": "trend_hold",
    "scalp_regime_day_pct": "regime_day_pct",
    "scalp_regime_hour_pct": "regime_hour_pct",
    "scalp_regime_exit": "regime_exit",
    "scalp_stance": "stance",
    "scalp_max_tick_pct": "max_tick_pct",
    "scalp_vol_window_min": "vol_window_min",
    "scalp_vol_tp_mult": "vol_tp_mult",
    "scalp_vol_sl_mult": "vol_sl_mult",
    "scalp_vol_trail_mult": "vol_trail_mult",
    "scalp_max_adds": "max_adds",
    "scalp_add_trigger_pct": "add_trigger_pct",
    "scalp_add_ratio": "add_ratio",
    "scalp_max_position_amount": "max_position_amount",
    "scalp_commission_pct": "commission_pct",
    "scalp_sell_tax_pct": "sell_tax_pct",
}

# 같은 지수의 정방향 ↔ 1배 인버스 ETF. 둘 다 관심종목에 있으면 자동으로 짝을 짓는다 (명시한 짝이 우선).
KNOWN_INVERSE_PAIRS = {
    "069500": "114800",  # KODEX 200 ↔ KODEX 인버스 (코스피200)
    "229200": "251340",  # KODEX 코스닥150 ↔ KODEX 코스닥150선물인버스
}


MAX_WATCHLIST = 10  # 관심종목 최대 개수 (종목당 초당 1회 호가 조회 - 실전 초당 20건 한도 안에서)


class SettingsError(ValueError):
    """설정 값이 형식·범위·계좌별 규칙을 어길 때. 메시지는 대시보드에 그대로 보여 주는 한국어 문장이다.

    Attributes:
        field: 문제가 된 설정 필드 이름 (대시보드가 그 칸으로 이동하는 데 씀, 모르면 None).
    """

    def __init__(self, msg: str, field: Optional[str] = None) -> None:
        """
        Args:
            msg: 한국어 오류 문장.
            field: 문제가 된 필드 이름.
        """
        super().__init__(msg)
        self.field = field


_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

# 삭제한 설정 필드. 예전 설정 파일에 남아 있으면 읽을 때 버린다 - 모르는 필드로 거부하면 실전 설정 파일 전체가
# '깨진 파일'이 되어 계좌 기본값(1회 주문 상한 등)으로 기동한다.
#   scalp_no_entry_windows: 초단타 진입 금지 구간 (2026-10-21 사용자 요청으로 삭제)
REMOVED_FIELDS = ("scalp_no_entry_windows",)

# 삭제한 설정 값 → 대신 쓸 값. 예전 설정 파일·.env 에 남아 있으면 읽을 때 바꾼다 (이유는 REMOVED_FIELDS 와 같다).
#   trade_reviewer jev/both: JEV 검토기 (2026-11-01 사용자 요청으로 삭제)
REMOVED_VALUES = {"trade_reviewer": {"jev": "local", "both": "local"}}


def _current_value(name: str, value: str) -> str:
    """삭제한 설정 값(REMOVED_VALUES)이면 대신 쓸 값, 아니면 그대로 (바꾸면 로그를 남긴다)."""
    new = REMOVED_VALUES.get(name, {}).get(value, value)
    if new != value:
        logger.info("삭제된 설정 값 %s=%s → %s", name, value, new)
    return new


def _flag(name: str, raw: Any) -> bool:
    """켜기/끄기 값: bool 또는 "true"/"false"/"1"/"0" 만 허용

    Raises:
        ValueError: 켜기/끄기로 읽을 수 없는 값 ("yes"/"no"/"on"/"off" 도 허용).
    """
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in ("true", "1", "on", "yes"):
        return True
    if text in ("false", "0", "off", "no"):
        return False
    raise ValueError(f"{name}: 켜기/끄기 값이 아님 ({raw!r})")


def _number(name: str, raw: Any, integer: bool) -> float:
    """JSON/폼 값 → 숫자. bool·NaN·무한대·소수 정수를 거부한다 (조용히 잘라 쓰지 않음)

    Args:
        name: 오류 메시지에 쓸 필드 이름.
        raw: 원본 값 (숫자 또는 숫자 문자열).
        integer: True 면 정수만 허용하고 int 로 돌려준다.

    Returns:
        변환된 숫자 (integer=True 면 int).

    Raises:
        ValueError: 숫자가 아니거나, 유한하지 않거나, 정수여야 하는데 소수인 경우.
    """
    if isinstance(raw, bool) or raw is None:
        raise ValueError(f"{name}: 숫자가 아님 ({raw!r})")
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError(f"{name}: 유한한 숫자가 아님 ({raw!r})")
    if integer:
        if value != int(value):
            raise ValueError(f"{name}: 정수여야 함 ({raw!r})")
        return int(value)
    return value


@dataclass
class BotSettings:
    """봇 운영 설정 (대시보드에서 편집, config/bot_settings.<env>.json 에 저장).

    apply() 가 main 모듈 전역을 갱신하는 방식으로 적용된다. RESTART_FIELDS(관심종목·검토기·전략)는
    세션 시작 시에만 읽으므로 다음 시작 때 반영되고, 나머지는 봇이 매 틱 전역을 읽어 즉시 반영된다.
    실전 계좌는 validate_for_profile 이 1회 주문 상한(0 불가·.env MAX_ORDER_AMOUNT 이하)을 강제한다.
    """

    watchlist: Dict[str, str] = field(default_factory=lambda: {"069500": "KODEX 200"})
    # 짝 종목(정방향 ↔ 인버스). 짝 중 한쪽을 보유·주문 중이면 다른 쪽은 사지 않는다. {코드: 짝코드} 한 방향만 적어도 된다.
    pairs: Dict[str, str] = field(default_factory=dict)
    strategy: str = "scalp"  # scalp(초단타) / swing_rsi(일봉 RSI 과매도 매수)
    # 공통 한도
    max_position_pct: float = 20.0
    kill_switch_loss_pct: float = 3.0  # 양수 % (3.0 → -3% 에서 발동)
    trade_reviewer: str = "local"
    review_cooldown_sec: int = 300
    # swing_rsi
    rsi_buy_threshold: float = 30.0
    min_order_interval_sec: int = 60
    max_buys_per_stock_per_day: int = 3
    # scalp (strategy_builder/strategies/scalper.py 의 ScalpParams 참고)
    scalp_mode: str = "momentum"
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
    # 매도1-매수1 스프레드가 이보다 넓으면 진입 안 함(%). 0.1→0.04 (2026-10-07): 실틱 6일 재생에서 넓은 스프레드
    # 진입이 비용 전부터 손실 - 069500·091160 처럼 좁은 순간만 산다. 저가 인버스는 1호가가 0.1%↑
    scalp_max_spread_pct: float = 0.04
    scalp_min_tp_ticks: int = 3  # 익절 폭 하한(호가 칸, 0=끔) - 저가 종목은 % 보다 이 값이 적용됨
    scalp_min_sl_ticks: int = 2  # 손절 폭 하한(호가 칸, 0=끔)
    scalp_trend_hold: bool = True  # 추세 중엔 고정 익절·보유시간으로 팔지 않고 트레일링으로만
    # 세부 조정 (2026-09-30 추가 - 그 전에는 엔진 기본값 고정). 돌파 폭·추격 한도는 9/30 실틱(9종목)과 분봉 20일
    # 재생 모두에서 거래당 손실을 줄였다(균형형: 틱 -0.084→-0.067%, 분봉 -0.124→-0.095%). 기대값을 양으로 만들지는 못함
    scalp_breakout_min_ticks: int = 2  # 돌파 폭 하한(호가 칸) - 1 이면 고가보다 1칸만 높아도 돌파
    scalp_min_range_ticks: int = 0  # 돌파 구간 고저폭 하한(칸, 0=끔) - 좁은 박스의 돌파 배제
    scalp_max_chase_pct: float = 0.1  # 추세선 대비 이격 상한(%, 0=끔) - 멀리 올라간 돌파는 추격하지 않음
    scalp_fast_sec: int = 10  # 빠른 EMA 시정수(초)
    scalp_slow_sec: int = 60  # 느린 EMA 시정수(초) - 켠 뒤 이만큼 지나야 매매 시작
    scalp_window_sec: int = 120  # reversion: 평균·표준편차 창(초)
    scalp_reversion_z: float = 2.0  # reversion: 평균 대비 -z 표준편차 이하에서 반등하면 매수
    scalp_trail_activate_pct: float = 0.10  # 트레일링 발동 수익(%) - 실제 발동선은 트레일 폭 + 2칸 이상
    scalp_trend_hold_mult: float = 6.0  # 추세 보유 시 보유시간 상한 = 최대 보유 × 이 값
    scalp_max_consecutive_losses: int = 3  # 연속 손실 이 횟수면 일시 중지 (0=끔)
    scalp_pause_after_losses_sec: int = 600  # 연속 손실 뒤 진입 중지 시간(초)
    scalp_no_entry_after: str = "15:10"  # 이 시각 이후 신규 진입 금지 (장 마감 정리 15:20 이전)
    # 스테이지 1 국면 판단 (모든 프리셋 공통 - PRESET_FIELDS 밖): 종목 자체 또는 시장 기준 종목이 시가 대비
    # -day% 이하 / 60분 -hour% 이하면 신규·추가 매수 중지, exit 면 손실 중 보유분 청산. 0 = 끔.
    # 분봉 20일 재생(7종목+시장 069500 함께): 합계 -112k→-85k, 시장 하락일 7일 -36k→-23k (2026-09-30)
    scalp_regime_day_pct: float = 1.0
    scalp_regime_hour_pct: float = 0.5
    scalp_regime_exit: bool = True
    scalp_regime_ref: str = "069500"  # 시장 기준 종목 (관심종목에 없으면 종목 자체만 본다, 빈 값 = 시장 기준 없음)
    # 시장 스탠스 (strategies/market_stance.py, PRESET_FIELDS 밖): 위 기준 종목의 전일 종가 대비 등급으로 급락이면 신규·추가
    # 매수 중지, 약세면 1회 금액 ×0.75. 기본 끔 - 재생 평가(2026-10-29, research-log §2-18)에서 1년 1분봉은 손실을 줄였지만
    # 최근 틱 17일은 −1,000원 허용폭을 넘게 나빠 미리 정한 규칙대로 끔으로 두고, 섀도 켬/끔 비교로 근거를 쌓는다
    scalp_stance: bool = False
    # 호가 1칸이 가격의 이 % 초과면 진입 안 함 (0=끔). 저가 인버스(1칸 0.1~0.23%)는 신호 이익(0.01% 안팎)보다
    # 비용이 훨씬 커서 막는다 - 재생 손실 -436k→-303k (2026-09-30)
    scalp_max_tick_pct: float = 0.08
    # 변동성 폭: 최근 N분 평균 1분 고저폭 × 배수로 익절·손절·트레일 폭 (0=끔 - 위 % 고정). 각 폭은 % 설정의 0.5~3배.
    # 분봉 20일 재생에서 손절 비율 49→40%, 거래당 -0.147→-0.127%p (2026-09-30). 실틱 표본이 작아 기본은 끔
    scalp_vol_window_min: int = 0
    scalp_vol_tp_mult: float = 3.0
    scalp_vol_sl_mult: float = 2.0
    scalp_vol_trail_mult: float = 1.0
    scalp_max_adds: int = 0  # 추가매수 횟수 (0=끔). 횡보장 재생에서 손실을 키워 기본은 끔
    scalp_add_trigger_pct: float = 0.15  # 추가매수 조건: 평균단가 대비 수익(%)
    scalp_add_ratio: float = 0.5  # 추가 수량 = 직전 매수 수량 × 비율
    scalp_max_position_amount: int = 0  # 종목 보유 금액 상한(원, 0 = 1회 매수 금액의 2배)
    # 비용(%): 본전 손절선·연속 손실 판단·손익 표시에 쓴다. 증권사 수수료 등급에 맞춘다
    scalp_commission_pct: float = 0.015  # 편도 수수료
    scalp_sell_tax_pct: float = 0.0  # 매도 거래세 (ETF 0, 주식 약 0.15~0.2)
    # 1회 주문 금액 상한(원, 0 = 제한 없음). 실전은 0 불가·최대치(profile.order_ceiling) 이하 - validate_for_profile
    max_order_amount: int = 0
    # 하루 손실 한도(원, 0 = 끔): 오늘 초단타 실현손익 합이 -이 값 이하면 그날 신규·추가 매수 중지 (매도는 계속)
    daily_loss_limit: int = 0
    # 섀도(가상) 매매: 현재 설정·프리셋별 가상 엔진을 같은 틱으로 돌려 비교 기록 (주문·KIS 호출 없음)
    shadow_presets: bool = True
    # 자산배분 (strategy=alloc, strategies/allocation.py). 기본값 근거: research-log §3, 스펙 2026-10-21
    alloc_assets: str = ",".join(DEFAULT_ASSETS)  # 위험자산 코드 (쉼표, 1~8개)
    alloc_cash_code: str = ""  # 남는 비중을 담을 현금 ETF (빈 값 = 예수금으로 둠 - 100만원 예산에서 단기채 1주가 11%)
    alloc_signal: str = ALLOC_DEFAULT_SIGNAL  # ma120(120일선) / composite(이평 3 + 모멘텀 3 평균) / rotation(추세 순환 - 3·6·12개월 평균 상위 2개, 늘 투자, 위험자산 3개 이상)
    alloc_vol_target_pct: float = 12.0  # 포트폴리오 연 변동성 목표(%)
    alloc_cov_days: int = 20  # 공분산 일수
    alloc_band_pct: float = 5.0  # 재조정 폭(%p, 반올림 목표 기준)
    alloc_exec_time: str = "15:10"  # 재조정 시각 (재주문 3회가 15:18 안에 끝나게 09:10~15:12)
    alloc_budget: int = 1_000_000  # 예산(원). 실전 최대치는 .env ALLOC_MAX_BUDGET (올릴 때 '예산 변경')
    alloc_max_order_amount: int = 300_000  # 1회 주문 상한(원). 실전 ≤ .env MAX_ORDER_AMOUNT (올릴 때 '상한 변경')
    alloc_max_trade_pct: float = 100.0  # 한 번 재조정 매도+매수 총액 상한(예산의 %)
    alloc_max_drawdown_pct: float = 15.0  # 고점 대비 낙폭 한도(%) - 넘으면 대상 종목 전량 매도·정지
    alloc_dry_run: bool = True  # 주문하지 않고 계획만 기록 (실전 첫날 확인용)
    # 오버나잇 (strategy=scalp 에 붙음, runtime/overnight.py, 스펙 2026-10-30): 15:12~15:18 남은 현금으로 사서 다음 세션
    # 시작 때 판다. 기본 종목 102110(TIGER 200) = 사전 등록 평가 선택(코스피200, research-log §2-21). 프리셋 밖.
    # 실전은 켤 때 '오버나잇 켜기'·예산 인상 '예산 변경' 확인. 켜기·종목은 다음 봇 시작부터(RESTART_FIELDS)
    overnight_enabled: bool = False
    overnight_codes: str = "102110"  # 오버나잇 종목 (쉼표, 1~3개 균등, 관심종목과 겹치면 안 됨)
    overnight_budget: int = 1_000_000  # 예산(원). 실전 최대치는 .env OVERNIGHT_MAX_BUDGET (올릴 때 '예산 변경')
    overnight_max_drawdown_pct: float = 15.0  # 누적 손익의 고점 대비 낙폭 한도(예산 대비 %) - 넘으면 매수 중지·'재개'
    overnight_dry_run: bool = True  # 주문하지 않고 계획만 기록 (실전 첫날 확인용)
    # 뉴스 스탠스 (strategies/news.py, 스펙 2026-10-22 §5-2): 스탠스 파일의 판단을 자산배분 비중·초단타 매수에 반영하는 한도.
    # 전략 파라미터가 아니라 노출 조절 한도라 프리셋에 넣지 않는다. 실전은 한도를 올릴 때 '스탠스 한도 변경' 확인
    news_enabled: bool = True  # False 면 스탠스를 읽지 않고 지금과 똑같이 동작
    news_auto: bool = False  # 평일 아침 이 대시보드가 Claude Code 로 /news --scheduled 실행 (news_enabled 도 켜져 있어야)
    news_tilt_max_pct: float = 10.0  # 기존 종목이 기본 비중에서 움직일 수 있는 폭 (±%p, 0~20)
    news_sat_each_pct: float = 5.0  # 위성 종목 하나의 상한 (%, 0~20, 합계 상한 이하)
    news_sat_max_pct: float = 10.0  # 위성 종목 합계의 상한 (%, 0~20)

    # -- 검증 -----------------------------------------------------------------

    def validate(self) -> "BotSettings":
        """필드 형식·범위와 짝 종목 규칙을 검사한다 (계좌별 규칙은 validate_for_profile).

        Returns:
            self (체이닝용).

        Raises:
            SettingsError: 관심종목 비어 있음·개수 초과·코드 형식 오류, 범위 밖 값, 잘못된 짝.
        """
        if not self.watchlist:
            raise SettingsError("관심종목이 비어 있습니다", "watchlist")
        if len(self.watchlist) > MAX_WATCHLIST:
            raise SettingsError(f"관심종목은 {MAX_WATCHLIST}개 이하로 설정하세요 (종목당 초당 1회 호가 조회)", "watchlist")
        for code, name in self.watchlist.items():
            if not _CODE_RE.match(str(code)):
                raise SettingsError(f"종목코드 형식 오류: {code!r} (6자리)", "watchlist")
            if not str(name).strip():
                raise SettingsError(f"종목명이 비어 있습니다: {code}", "watchlist")
        checks = [
            (self.strategy in STRATEGIES, "전략은 scalp/swing_rsi/alloc", "strategy"),
            (0 < self.rsi_buy_threshold <= 100, "RSI 기준은 0~100", "rsi_buy_threshold"),
            (5 <= self.min_order_interval_sec <= 3600, "주문 간격은 5~3600초", "min_order_interval_sec"),
            (0 <= self.max_buys_per_stock_per_day <= 50, "하루 매수 횟수는 0~50", "max_buys_per_stock_per_day"),
            (0 < self.max_position_pct <= 100, "종목 비중 한도는 0~100%", "max_position_pct"),
            (0.5 <= self.kill_switch_loss_pct <= 50, "킬 스위치 손실률은 0.5~50%", "kill_switch_loss_pct"),
            (self.trade_reviewer in ("off", "local"), "검토기는 off/local", "trade_reviewer"),
            (0 <= self.review_cooldown_sec <= 86400, "재검토 대기는 0~86400초", "review_cooldown_sec"),
            (self.scalp_mode in ("momentum", "reversion"), "초단타 진입 방식은 momentum/reversion", "scalp_mode"),
            (10_000 <= self.scalp_order_amount <= 1_000_000_000, "초단타 1회 매수 금액은 1만~10억원", "scalp_order_amount"),
            (0.02 <= self.scalp_take_profit_pct <= 10, "초단타 익절은 0.02~10%", "scalp_take_profit_pct"),
            (0.02 <= self.scalp_stop_loss_pct <= 10, "초단타 손절은 0.02~10%", "scalp_stop_loss_pct"),
            (0 <= self.scalp_trailing_pct <= 10, "초단타 트레일링은 0~10%", "scalp_trailing_pct"),
            (10 <= self.scalp_max_hold_sec <= 23400, "초단타 최대 보유는 10~23400초", "scalp_max_hold_sec"),
            (0 <= self.scalp_max_trades_per_day <= 500, "초단타 하루 거래는 0~500회", "scalp_max_trades_per_day"),
            (5 <= self.scalp_breakout_sec <= 3600, "돌파 기준 구간은 5~3600초", "scalp_breakout_sec"),
            (self.scalp_trend_sec == 0 or 60 <= self.scalp_trend_sec <= 7200, "추세 필터는 0(끔) 또는 60~7200초", "scalp_trend_sec"),
            (0 <= self.scalp_min_imbalance <= 10, "매수잔량 비율 하한은 0~10", "scalp_min_imbalance"),
            (0 <= self.scalp_cooldown_sec <= 3600, "청산 후 대기는 0~3600초", "scalp_cooldown_sec"),
            (0 <= self.max_order_amount <= 10_000_000_000, "1회 주문 상한은 0~100억원", "max_order_amount"),
            (0 <= self.daily_loss_limit <= 1_000_000_000, "하루 손실 한도는 0(끔)~10억원", "daily_loss_limit"),
            (0.01 <= self.scalp_max_spread_pct <= 5, "스프레드 상한은 0.01~5%", "scalp_max_spread_pct"),
            (0 <= self.scalp_min_tp_ticks <= 20, "익절 최소 호가 칸은 0~20", "scalp_min_tp_ticks"),
            (0 <= self.scalp_min_sl_ticks <= 20, "손절 최소 호가 칸은 0~20", "scalp_min_sl_ticks"),
            (1 <= self.scalp_breakout_min_ticks <= 20, "돌파 폭 하한은 1~20칸", "scalp_breakout_min_ticks"),
            (0 <= self.scalp_min_range_ticks <= 50, "돌파 구간 폭 하한은 0(끔)~50칸", "scalp_min_range_ticks"),
            (0 <= self.scalp_max_chase_pct <= 5, "추격 한도는 0(끔)~5%", "scalp_max_chase_pct"),
            (2 <= self.scalp_fast_sec <= 600, "빠른 EMA 는 2~600초", "scalp_fast_sec"),
            (10 <= self.scalp_slow_sec <= 3600, "느린 EMA 는 10~3600초", "scalp_slow_sec"),
            (self.scalp_fast_sec < self.scalp_slow_sec, "빠른 EMA 는 느린 EMA 보다 짧아야 합니다", "scalp_fast_sec"),
            (20 <= self.scalp_window_sec <= 3600, "되돌림 평균 창은 20~3600초", "scalp_window_sec"),
            (0.5 <= self.scalp_reversion_z <= 5, "되돌림 z 기준은 0.5~5", "scalp_reversion_z"),
            (0 <= self.scalp_trail_activate_pct <= 10, "트레일링 발동 수익은 0~10%", "scalp_trail_activate_pct"),
            (1 <= self.scalp_trend_hold_mult <= 20, "추세 보유 배수는 1~20", "scalp_trend_hold_mult"),
            (0 <= self.scalp_max_consecutive_losses <= 20, "연속 손실 중지 횟수는 0(끔)~20", "scalp_max_consecutive_losses"),
            (0 <= self.scalp_pause_after_losses_sec <= 7200, "연속 손실 뒤 중지 시간은 0~7200초", "scalp_pause_after_losses_sec"),
            (bool(_HHMM_RE.match(self.scalp_no_entry_after)) and "09:00" <= self.scalp_no_entry_after <= "15:20",
             "신규 진입 마감 시각은 09:00~15:20 (HH:MM)", "scalp_no_entry_after"),
            (self.scalp_regime_day_pct == 0 or 0.2 <= self.scalp_regime_day_pct <= 10,
             "일간 하락 기준은 0(끔) 또는 0.2~10%", "scalp_regime_day_pct"),
            (self.scalp_regime_hour_pct == 0 or 0.1 <= self.scalp_regime_hour_pct <= 10,
             "시간 하락 기준은 0(끔) 또는 0.1~10%", "scalp_regime_hour_pct"),
            (self.scalp_regime_ref == "" or bool(_CODE_RE.match(self.scalp_regime_ref.upper())),
             "시장 기준 종목은 6자리 종목코드 또는 빈 값", "scalp_regime_ref"),
            (0 <= self.scalp_max_tick_pct <= 5, "호가 1칸 비용 상한은 0(끔)~5%", "scalp_max_tick_pct"),
            (self.scalp_vol_window_min == 0 or 2 <= self.scalp_vol_window_min <= 60, "변동성 폭 기간은 0(끔) 또는 2~60분", "scalp_vol_window_min"),
            (0.5 <= self.scalp_vol_tp_mult <= 10, "변동성 익절 배수는 0.5~10", "scalp_vol_tp_mult"),
            (0.5 <= self.scalp_vol_sl_mult <= 10, "변동성 손절 배수는 0.5~10", "scalp_vol_sl_mult"),
            (0.2 <= self.scalp_vol_trail_mult <= 10, "변동성 트레일 배수는 0.2~10", "scalp_vol_trail_mult"),
            (0 <= self.scalp_max_adds <= 5, "추가매수 횟수는 0~5", "scalp_max_adds"),
            (0 <= self.scalp_commission_pct <= 1, "수수료는 0~1%", "scalp_commission_pct"),
            (0 <= self.scalp_sell_tax_pct <= 1, "매도 거래세는 0~1%", "scalp_sell_tax_pct"),
            (0.02 <= self.scalp_add_trigger_pct <= 5, "추가매수 조건 수익은 0.02~5%", "scalp_add_trigger_pct"),
            (0.1 <= self.scalp_add_ratio <= 1, "추가 수량 비율은 0.1~1", "scalp_add_ratio"),
            (self.scalp_max_position_amount == 0 or self.scalp_max_position_amount >= self.scalp_order_amount,
             "종목 보유 금액 상한은 0(자동) 또는 1회 매수 금액 이상", "scalp_max_position_amount"),
        ]
        for ok, msg, name in checks + self._alloc_checks() + self._news_checks() + self._overnight_checks():
            if not ok:
                raise SettingsError(msg, name)
        self.effective_pairs()  # 짝 검증
        return self

    def _alloc_checks(self) -> List[Tuple[bool, str, str]]:
        """자산배분 필드 검사 목록 [(통과 여부, 문구, 필드)]."""
        codes = self.alloc_assets.split(",") if self.alloc_assets else []
        return [
            (1 <= len(codes) <= 8 and all(_CODE_RE.match(c) for c in codes) and len(set(codes)) == len(codes),
             "자산배분 위험자산은 6자리 종목코드 1~8개 (쉼표, 중복 없음)", "alloc_assets"),
            (self.alloc_cash_code == "" or (bool(_CODE_RE.match(self.alloc_cash_code))
                                            and self.alloc_cash_code not in codes),
             "현금 ETF 는 빈 값(예수금) 또는 위험자산이 아닌 6자리 종목코드", "alloc_cash_code"),
            (self.alloc_signal in SIGNAL_MODES, "자산배분 시그널은 ma120/composite/rotation", "alloc_signal"),
            (self.alloc_signal != "rotation" or len(codes) >= 3, "추세 순환(rotation)은 위험자산 3개 이상",
             "alloc_signal"),
            (1 <= self.alloc_vol_target_pct <= 50, "변동성 목표는 1~50%", "alloc_vol_target_pct"),
            (10 <= self.alloc_cov_days <= 120, "공분산 일수는 10~120일", "alloc_cov_days"),
            (0.5 <= self.alloc_band_pct <= 50, "재조정 폭은 0.5~50%p", "alloc_band_pct"),
            (bool(_HHMM_RE.match(self.alloc_exec_time)) and "09:10" <= self.alloc_exec_time <= "15:12",
             "재조정 시각은 09:10~15:12 (HH:MM)", "alloc_exec_time"),
            (10_000 <= self.alloc_budget <= 10_000_000_000, "자산배분 예산은 1만~100억원", "alloc_budget"),
            (10_000 <= self.alloc_max_order_amount <= 10_000_000_000, "자산배분 1회 주문 상한은 1만~100억원",
             "alloc_max_order_amount"),
            (1 <= self.alloc_max_trade_pct <= 200, "재조정 총 매매 한도는 예산의 1~200%", "alloc_max_trade_pct"),
            (1 <= self.alloc_max_drawdown_pct <= 50, "낙폭 한도는 1~50%", "alloc_max_drawdown_pct"),
        ]

    def _overnight_checks(self) -> List[Tuple[bool, str, str]]:
        """오버나잇 필드 검사 목록 [(통과 여부, 문구, 필드)].

        켜져 있으면 종목이 관심종목과 겹치면 안 된다 - 두 다리가 같은 종목을 사고팔면 잔고 전후 비교로 체결을 확인하는 방식이
        서로의 체결을 자기 것으로 센다(스펙 §2). 꺼져 있으면 겹쳐도 된다(기본 종목 102110 을 관심종목에 넣을 수 있게 - 켤 때
        다시 검사한다). 켜져 있으면 초단타 신규 진입 마감이 매수 시작(BUY_TIME) 이전이어야 한다.
        """
        from .overnight import BUY_TIME

        codes = self.overnight_codes.split(",") if self.overnight_codes else []
        overlap = sorted(set(codes) & set(self.watchlist)) if self.overnight_enabled else []
        return [
            ((not codes and not self.overnight_enabled)
             or (1 <= len(codes) <= 3 and all(_CODE_RE.match(c) for c in codes) and len(set(codes)) == len(codes)),
             "오버나잇 종목은 6자리 종목코드 1~3개 (쉼표, 중복 없음)", "overnight_codes"),
            (not overlap, "오버나잇 종목은 관심종목과 겹칠 수 없습니다 (잔고로 체결을 확인하는 방식이 섞입니다): "
             + ", ".join(overlap), "overnight_codes"),
            (10_000 <= self.overnight_budget <= 10_000_000_000, "오버나잇 예산은 1만~100억원", "overnight_budget"),
            (5 <= self.overnight_max_drawdown_pct <= 30, "오버나잇 낙폭 한도는 5~30%", "overnight_max_drawdown_pct"),
            (not self.overnight_enabled or self.scalp_no_entry_after <= BUY_TIME,
             f"오버나잇을 켜면 초단타 신규 진입 마감은 {BUY_TIME} 이전이어야 합니다 (매수 창과 겹치지 않게)",
             "scalp_no_entry_after"),
        ]

    def _news_checks(self) -> List[Tuple[bool, str, str]]:
        """뉴스 스탠스 한도 검사 목록 [(통과 여부, 문구, 필드)].

        음수를 거른다(음수 위성 합계 상한은 비율 계산에서 0 나눗셈·뒤집힌 부호를 부른다). 범위 검사가 먼저, 종목당 ≤ 합계는 그 뒤.
        """
        return [
            (0 <= self.news_tilt_max_pct <= 20, "스탠스 기울기 한도는 0~20%p", "news_tilt_max_pct"),
            (0 <= self.news_sat_each_pct <= 20, "위성 종목당 상한은 0~20%", "news_sat_each_pct"),
            (0 <= self.news_sat_max_pct <= 20, "위성 합계 상한은 0~20%", "news_sat_max_pct"),
            (self.news_sat_each_pct <= self.news_sat_max_pct, "위성 종목당 상한은 합계 상한 이하", "news_sat_each_pct"),
        ]

    def effective_pairs(self) -> Dict[str, str]:
        """
        양방향 짝 {코드: 짝코드} (대칭). 명시한 pairs + 둘 다 관심종목에 있는 알려진 인버스 짝.
        짝 종목이 관심종목에 없거나, 한 종목이 둘 이상과 짝이면 SettingsError.

        Returns:
            양방향으로 채운 {코드: 짝코드} (명시 짝이 자동 짝보다 우선).

        Raises:
            SettingsError: 자기 자신과 짝, 관심종목 밖 짝, 한 종목에 명시 짝 둘 이상.
        """
        out: Dict[str, str] = {}

        def link(a: str, b: str, explicit: bool) -> None:
            """a↔b 를 양방향으로 등록. 충돌 시 명시 짝이면 오류, 자동 짝이면 건너뛴다."""
            if a == b:
                raise SettingsError(f"종목 {a} 를 자기 자신과 짝지을 수 없습니다")
            for x, y in ((a, b), (b, a)):
                if x in out and out[x] != y:
                    if explicit:
                        raise SettingsError(f"종목 {x} 는 짝을 하나만 가질 수 있습니다 ({out[x]}, {y})")
                    return  # 자동 짝은 명시한 짝과 겹치면 건너뜀
            out[a], out[b] = b, a

        for a, b in self.pairs.items():
            if a not in self.watchlist or b not in self.watchlist:
                raise SettingsError(f"짝 종목은 둘 다 관심종목에 있어야 합니다 ({a} ↔ {b})")
            link(a, b, explicit=True)
        for a, b in KNOWN_INVERSE_PAIRS.items():
            if a in self.watchlist and b in self.watchlist:
                link(a, b, explicit=False)
        return out

    # -- 입출력 ---------------------------------------------------------------

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "BotSettings":
        """JSON/폼 dict → 검증된 설정. 빠진 필드는 기본값, 값은 기본값의 타입에 맞춰 변환한다.

        코드는 대문자·공백 제거, 문자열 설정은 소문자로 맞춘다. 저장 파일에 새 필드가 없어도 읽히도록
        기본값 위에 덮어쓴다 (버전 호환).

        Args:
            data: 필드 이름 → 값.

        Returns:
            validate() 를 통과한 새 설정 (계좌별 규칙은 호출자가 validate_for_profile 로 검사).

        Raises:
            SettingsError: 알 수 없는 필드(삭제한 필드 REMOVED_FIELDS 는 버리고 삭제한 값 REMOVED_VALUES 는 바꿈),
                형식 오류, 범위 밖 값.
        """
        dropped = [k for k in REMOVED_FIELDS if k in data]
        if dropped:
            logger.info("삭제된 설정 무시: %s", ", ".join(dropped))
            data = {k: v for k, v in data.items() if k not in REMOVED_FIELDS}
        known = {f.name: f for f in fields(cls)}
        unknown = set(data) - set(known)
        if unknown:
            raise SettingsError(f"알 수 없는 설정: {sorted(unknown)}")
        values = asdict(cls())
        values.update(data)
        converted: Dict[str, Any] = {}
        try:
            for name, raw in values.items():
                default = getattr(cls(), name)
                if name == "watchlist":
                    converted[name] = {str(k).strip().upper(): str(v).strip() for k, v in dict(raw).items()}
                elif name == "pairs":
                    converted[name] = {str(k).strip().upper(): str(v).strip().upper()
                                       for k, v in dict(raw or {}).items() if str(k).strip() and str(v).strip()}
                elif name == "alloc_assets":
                    converted[name] = ",".join(c.strip().upper() for c in str(raw).split(",") if c.strip())
                elif name == "alloc_cash_code":
                    converted[name] = str(raw).strip().upper()
                elif name == "overnight_codes":
                    converted[name] = ",".join(c.strip().upper() for c in str(raw).split(",") if c.strip())
                elif isinstance(default, bool):
                    converted[name] = _flag(name, raw)
                elif isinstance(default, str):
                    converted[name] = str(raw).strip().lower()
                elif isinstance(default, (int, float)) and not isinstance(default, bool):
                    converted[name] = _number(name, raw, integer=isinstance(default, int))
                else:
                    converted[name] = raw
        except (TypeError, ValueError, AttributeError, OverflowError) as e:
            raise SettingsError(f"설정 값 형식 오류: {e}") from e
        for name in REMOVED_VALUES:
            converted[name] = _current_value(name, converted[name])
        return cls(**converted).validate()

    @classmethod
    def defaults_for(cls, profile: str) -> "BotSettings":
        """프로필별 기본값. 실전은 소액(10만원) 계좌 기준: 1주 가격이 낮은 고유동 ETF, 1회 9만원.

        검토기·전략은 .env 의 TRADE_REVIEWER / STRATEGY 를 따른다. 실전은 1회 매수 금액이 상한을 넘지 않게 맞춘다.

        Args:
            profile: "demo" 또는 "real".

        Returns:
            validate()·validate_for_profile() 을 통과한 설정.

        Raises:
            SettingsError: .env 값이 허용 범위 밖일 때.
        """
        base = cls(
            trade_reviewer=_current_value("trade_reviewer",
                                          os.environ.get("TRADE_REVIEWER", "local").strip().lower() or "local"),
            strategy=os.environ.get("STRATEGY", "scalp").strip().lower() or "scalp",
        )
        if profile == "real":
            cap = profile_max_order_amount("real")
            base = replace(
                base,
                watchlist={"229200": "KODEX 코스닥150"},
                scalp_order_amount=max(10_000, min(90_000, cap)),  # 상한을 넘지 않게
                max_position_pct=100.0,
                scalp_max_trades_per_day=20,
                max_order_amount=cap,
                news_auto=True,
                **_alloc_caps_for("real"),
                **_overnight_caps_for("real"),
            )
        return base.validate().validate_for_profile(profile)

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "BotSettings":
        """프로필 설정 파일을 읽는다. 없으면 프로필 기본값 (모의는 예전 공용 파일도 확인).

        max_order_amount 가 없는 예전 파일은 프로필 기본 상한으로 채운다 - 실전이 0(제한 없음)으로 읽히는 사고 방지.
        2026-09-30 세부 조정 필드가 없는 파일은 저장했던 프리셋의 값으로 채운다 (presets.fill_late_preset_fields).

        Args:
            path: 설정 파일 경로 (None 이면 resolve_path 규칙).

        Returns:
            계좌별 규칙까지 통과한 설정.

        Raises:
            SettingsError: JSON 객체가 아니거나 값이 규칙을 어길 때.
            json.JSONDecodeError: 파일이 JSON 이 아닐 때.
            OSError: 파일을 읽지 못할 때.
        """
        from .presets import fill_late_preset_fields
        from .profile import current, legacy_settings_path

        profile = current()
        path = resolve_path(path)
        if not path.exists() and path == resolve_path(None) and profile == "demo" and legacy_settings_path().exists():
            path = legacy_settings_path()
        if not path.exists():
            return cls.defaults_for(profile)
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise SettingsError(f"설정 파일 형식 오류: JSON 객체가 아님 ({type(data).__name__})")
        if "max_order_amount" not in data:
            # 상한 필드가 생기기 전 파일: 실전이 '제한 없음(0)' 으로 읽히지 않도록 프로필 기본값을 채운다
            data["max_order_amount"] = profile_max_order_amount(profile)
        for k, v in {**_alloc_caps_for(profile), **_overnight_caps_for(profile)}.items():
            # 자산배분·오버나잇 필드가 생기기 전 파일: 기본값이 .env 최대치보다 크면 파일 전체가 거부되므로 최대치 안으로
            data.setdefault(k, v)
        data.setdefault("news_auto", profile == "real")  # 필드가 생기기 전 파일: 실전은 켬, 모의는 끔
        fill_late_preset_fields(data)
        return cls.from_dict(data).validate_for_profile(profile)

    def validate_for_profile(self, profile: str) -> "BotSettings":
        """계좌별 규칙: 실전은 상한 필수(0 불가)·최대치 이하, 1회 매수 금액은 상한 이하

        최대치(order_ceiling)는 .env 의 MAX_ORDER_AMOUNT(실전 기본 100만원)로만 바뀐다 - 화면 오타로 큰 금액이
        들어가지 않게. 상한을 올릴 때의 '상한 변경' 확인은 대시보드 API 가 따로 검사한다.

        Args:
            profile: "demo" 또는 "real".

        Returns:
            self (체이닝용).

        자산배분: 실전 예산은 .env ALLOC_MAX_BUDGET(기본 100만원) 이하, 1회 주문 상한은 MAX_ORDER_AMOUNT 최대치 이하
        (둘 다 하한 1만원이라 0 불가). 올릴 때의 '예산 변경'·'상한 변경' 확인은 대시보드 API 가 검사한다.

        Raises:
            SettingsError: 실전 상한 0, 최대치 초과, 1회 매수 금액이 상한 초과, 자산배분 예산·상한 최대치 초과.
        """
        from .profile import alloc_budget_ceiling, order_ceiling, overnight_budget_ceiling

        ceiling = order_ceiling(profile)  # type: ignore[arg-type]
        budget_ceiling = alloc_budget_ceiling(profile)  # type: ignore[arg-type]
        if budget_ceiling and self.alloc_budget > budget_ceiling:
            raise SettingsError(f"자산배분 예산은 {budget_ceiling:,}원 이하로 설정하세요 (최대치는 .env 의 ALLOC_MAX_BUDGET)",
                                "alloc_budget")
        night_ceiling = overnight_budget_ceiling(profile)  # type: ignore[arg-type]
        if night_ceiling and self.overnight_budget > night_ceiling:
            raise SettingsError(f"오버나잇 예산은 {night_ceiling:,}원 이하로 설정하세요 (최대치는 .env 의 "
                                "OVERNIGHT_MAX_BUDGET)", "overnight_budget")
        if ceiling and self.alloc_max_order_amount > ceiling:
            raise SettingsError(f"자산배분 1회 주문 상한은 {ceiling:,}원 이하로 설정하세요 (최대치는 .env 의 "
                                "MAX_ORDER_AMOUNT)", "alloc_max_order_amount")
        cap = self.max_order_amount
        if profile == "real" and cap <= 0:
            raise SettingsError("실전 계좌는 1회 주문 상한을 0(제한 없음)으로 둘 수 없습니다", "max_order_amount")
        if ceiling and (cap <= 0 or cap > ceiling):
            raise SettingsError(f"1회 주문 상한은 {ceiling:,}원 이하로 설정하세요 (최대치는 .env 의 MAX_ORDER_AMOUNT)",
                                "max_order_amount")
        if cap and self.scalp_order_amount > cap:
            raise SettingsError(f"1회 매수 금액({self.scalp_order_amount:,}원)은 1회 주문 상한 {cap:,}원 이하로 설정하세요",
                                "scalp_order_amount")
        return self

    def save(self, path: Optional[Path] = None) -> None:
        """임시 파일에 쓴 뒤 os.replace 로 교체한다 (쓰는 도중 종료돼도 기존 파일이 깨지지 않게).

        Args:
            path: 저장 경로 (None 이면 resolve_path 규칙).

        Raises:
            OSError: 폴더 생성·쓰기·교체 실패 (Windows 에서 파일이 잠긴 경우 등).
        """
        path = resolve_path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def to_dict(self) -> Dict[str, Any]:
        """JSON 직렬화용 dict 사본."""
        return asdict(self)

    # -- 적용 -----------------------------------------------------------------

    def scalp_params(self, base: Optional["ScalpParams"] = None) -> "ScalpParams":
        """초단타 엔진 파라미터. SCALP_FIELD_MAP 의 필드만 이 설정 값으로 덮어쓴다.

        Args:
            base: 덮어쓸 바탕 (None 이면 ScalpParams 기본값).

        Returns:
            새 ScalpParams (base 는 바꾸지 않는다).
        """
        from strategy_builder.strategies import ScalpParams

        return replace(base or ScalpParams(), **{dst: getattr(self, src) for src, dst in SCALP_FIELD_MAP.items()})

    def alloc_params(self) -> AllocParams:
        """자산배분 전략 파라미터 (alloc_* 필드)."""
        return AllocParams(assets=tuple(self.alloc_assets.split(",")), cash_code=self.alloc_cash_code,
                           signal=self.alloc_signal, vol_target=self.alloc_vol_target_pct,
                           cov_days=self.alloc_cov_days, band=self.alloc_band_pct)

    def alloc_limits(self) -> AllocLimits:
        """자산배분 실행 한도·일정 (alloc_* 필드)."""
        return AllocLimits(budget=self.alloc_budget, max_order_amount=self.alloc_max_order_amount,
                           max_trade_pct=self.alloc_max_trade_pct, max_drawdown_pct=self.alloc_max_drawdown_pct,
                           exec_time=self.alloc_exec_time, dry_run=self.alloc_dry_run)

    def overnight_limits(self) -> "OvernightLimits":
        """오버나잇 한도·종목 (overnight_* 필드 + 1회 주문 상한 `max_order_amount`·수수료 `scalp_commission_pct`)."""
        from .overnight import OvernightLimits

        return OvernightLimits(codes=tuple(c for c in self.overnight_codes.split(",") if c),
                               budget=self.overnight_budget, max_order_amount=self.max_order_amount,
                               max_drawdown_pct=self.overnight_max_drawdown_pct, dry_run=self.overnight_dry_run,
                               commission_pct=self.scalp_commission_pct)

    def news_limits(self) -> NewsLimits:
        """뉴스 스탠스 한도 (news_tilt_max_pct·news_sat_each_pct·news_sat_max_pct). 켜짐 여부는 news_enabled."""
        return NewsLimits(tilt_max_pct=self.news_tilt_max_pct, sat_each_pct=self.news_sat_each_pct,
                          sat_max_pct=self.news_sat_max_pct)

    def apply(self, main_module: ModuleType) -> None:
        """main 모듈 전역에 반영 (봇 코드가 매 틱 읽는 값)

        한도·전략 파라미터·1회 주문 상한·짝은 실행 중에도 다음 틱부터 반영된다. WATCHLIST·STRATEGY·
        TRADE_REVIEWER(환경변수)도 갱신하지만 세션 시작 시에만 읽으므로 재시작 후 반영된다(RESTART_FIELDS).

        Args:
            main_module: 봇 main 모듈 (전역 변수를 직접 바꾼다).

        Raises:
            SettingsError: 짝 규칙 위반 (effective_pairs).
        """
        main_module.WATCHLIST = dict(self.watchlist)
        main_module.STRATEGY = self.strategy
        main_module.RSI_BUY_THRESHOLD = self.rsi_buy_threshold
        main_module.MIN_ORDER_INTERVAL_SEC = self.min_order_interval_sec
        main_module.MAX_BUYS_PER_STOCK_PER_DAY = self.max_buys_per_stock_per_day
        main_module.MAX_POSITION_PCT = self.max_position_pct
        main_module.KILL_SWITCH_LOSS_RATE = -abs(self.kill_switch_loss_pct) / 100
        main_module.REVIEW_COOLDOWN_SEC = self.review_cooldown_sec
        main_module.SCALP_PARAMS = self.scalp_params()
        main_module.MAX_ORDER_AMOUNT = self.max_order_amount  # 주문 직전 검사에 즉시 반영
        main_module.PAIRS = self.effective_pairs()  # 짝 종목 동시 보유 금지 (즉시 반영)
        main_module.DAILY_LOSS_LIMIT = self.daily_loss_limit  # 다음 매수 판단부터
        main_module.SHADOW_ENABLED = self.shadow_presets  # 다음 틱부터 (끄면 가상 포지션은 기록 없이 멈춤)
        main_module.REGIME_REF = self.scalp_regime_ref.upper()  # 스테이지 1 시장 기준 (다음 틱부터)
        main_module.ALLOC_PARAMS = self.alloc_params()  # 자산배분: 다음 계획(아침·재시도)부터
        main_module.ALLOC_LIMITS = self.alloc_limits()  # 실행 시각·한도·dry run 은 주문 직전에 다시 읽음
        main_module.OVERNIGHT_ENABLED = self.overnight_enabled  # 켜기·종목은 다음 세션부터, 한도·dry run 은 세션 중에도
        main_module.OVERNIGHT_LIMITS = self.overnight_limits()
        main_module.NEWS_ENABLED = self.news_enabled  # 뉴스 스탠스: 다음 스탠스 확인(재조정·매수 판단)부터
        main_module.NEWS_LIMITS = self.news_limits()
        os.environ["TRADE_REVIEWER"] = self.trade_reviewer

    def diff_requires_restart(self, other: "BotSettings") -> bool:
        """other 와 RESTART_FIELDS(관심종목·검토기·전략) 중 하나라도 다르면 True (재시작해야 반영)."""
        return any(getattr(self, f) != getattr(other, f) for f in RESTART_FIELDS)

    def changes_from(self, old: "BotSettings") -> List[str]:
        """old 대비 바뀐 항목을 '필드 이전→새' 문구로 돌려준다 (설정 변경 이벤트·로그용, 필드 선언 순서).

        관심종목·짝처럼 dict 인 필드는 추가 ``+코드(값)``·삭제 ``-코드(값)``·값 변경 ``코드(이전→새)`` 만 적는다.
        문자열은 빈 값이 보이도록 따옴표로 감싼다.

        Args:
            old: 바뀌기 전 설정.

        Returns:
            바뀐 항목 문구 목록. 같으면 빈 리스트.
        """
        def fmt(v: Any) -> str:
            """문자열은 repr(빈 값 구분), 나머지는 str."""
            return repr(v) if isinstance(v, str) else str(v)

        out: List[str] = []
        for f in fields(self):
            a, b = getattr(old, f.name), getattr(self, f.name)
            if a == b:
                continue
            if isinstance(a, dict) and isinstance(b, dict):
                parts = [f"+{k}({v})" for k, v in b.items() if k not in a]
                parts += [f"-{k}({v})" for k, v in a.items() if k not in b]
                parts += [f"{k}({a[k]}→{v})" for k, v in b.items() if k in a and a[k] != v]
                out.append(f"{f.name} {' '.join(parts)}")
            else:
                out.append(f"{f.name} {fmt(a)}→{fmt(b)}")
        return out
