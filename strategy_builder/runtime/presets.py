"""
운영 설정 프리셋 (대시보드 '운영 설정' 의 빠른 선택)

공개적으로 알려진 퀀트 전략 유형을 이 봇의 파라미터로 옮긴 것이다. 원래 전략은 대부분 일봉·분봉 기준이라
초 단위 틱에 맞게 기간과 폭을 줄였고, 수익을 보장하지 않는다. 쓰기 전에 쌓인 틱으로 비교해 볼 것:
    python scripts/scalp_backtest.py --ticks logs/real/ticks-날짜.jsonl --code 229200 --compare-presets

프리셋이 바꾸는 것은 전략 파라미터와 킬 스위치 손실률(수비형만 더 엄격하게)뿐이다.
돈의 크기(1회 주문 상한·1회 매수 금액·종목 비중·종목 보유 금액 상한), 관심종목·짝, 전략 선택, 검토기는 건드리지 않는다.
킬 스위치 손실률은 기본값(3%)보다 느슨하게 하지 않는다.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from .settings import SCALP_FIELD_MAP, BotSettings

if TYPE_CHECKING:
    from strategy_builder.strategies import ScalpParams

logger = logging.getLogger(__name__)

# 프리셋이 바꿀 수 있는 필드 (그 밖의 필드를 넣으면 테스트가 실패한다)
PRESET_FIELDS = frozenset({
    "kill_switch_loss_pct", "review_cooldown_sec",
    "rsi_buy_threshold", "min_order_interval_sec", "max_buys_per_stock_per_day",
    "scalp_mode", "scalp_take_profit_pct", "scalp_stop_loss_pct", "scalp_trailing_pct", "scalp_max_hold_sec",
    "scalp_max_trades_per_day", "scalp_breakout_sec", "scalp_trend_sec", "scalp_min_imbalance",
    "scalp_cooldown_sec", "scalp_max_spread_pct", "scalp_min_tp_ticks", "scalp_min_sl_ticks",
    "scalp_trend_hold", "scalp_max_adds", "scalp_add_trigger_pct", "scalp_add_ratio",
    "scalp_vol_window_min",  # 프리셋은 고정 % 폭으로 정의돼 있어 모두 끈다 (배수는 사용자 값 유지)
})
# 세부 조정 (2026-09-30): 진입 필터·EMA·되돌림·트레일 발동·추세 보유 배수·연속 손실 중지.
# 이 필드가 없는 예전 설정 파일은 나머지 프리셋 필드가 맞는 프리셋 값으로 채운다 (fill_late_preset_fields)
LATE_PRESET_FIELDS = frozenset({
    "scalp_breakout_min_ticks", "scalp_min_range_ticks", "scalp_max_chase_pct", "scalp_fast_sec", "scalp_slow_sec",
    "scalp_window_sec", "scalp_reversion_z", "scalp_trail_activate_pct", "scalp_trend_hold_mult",
    "scalp_max_consecutive_losses", "scalp_pause_after_losses_sec",
})
PRESET_FIELDS = PRESET_FIELDS | LATE_PRESET_FIELDS
# 나중에 프리셋 값을 바꾼 필드 - 예전 파일의 프리셋 판별에서 뺀다 (저장된 값은 그대로 둔다)
REVISED_PRESET_FIELDS = frozenset({"scalp_max_spread_pct"})  # 2026-10-07 스프레드 상한 하향


@dataclass(frozen=True)
class Preset:
    """운영 설정 프리셋 1개. values 는 PRESET_FIELDS 전체를 채운다 (전환 시 이전 프리셋 값이 남지 않게)."""

    key: str
    label: str
    summary: str  # 한 줄 설명 (화면 버튼 아래)
    inspired_by: str  # 참고한 전략 유형
    values: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        """API 응답용 dict (values 는 사본)."""
        return {"key": self.key, "label": self.label, "summary": self.summary,
                "inspired_by": self.inspired_by, "values": dict(self.values)}


PRESETS: List[Preset] = [
    Preset(
        key="defensive",
        label="수비형",
        summary="확실한 추세에서만 드물게 진입, 손실 한도 엄격",
        inspired_by="추세 필터 + 변동성 목표 방식 (위험 우선 운용)",
        values={
            "kill_switch_loss_pct": 2.0,
            "review_cooldown_sec": 600,
            "rsi_buy_threshold": 25.0, "min_order_interval_sec": 300, "max_buys_per_stock_per_day": 1,
            "scalp_mode": "momentum",
            "scalp_take_profit_pct": 0.35, "scalp_stop_loss_pct": 0.15, "scalp_trailing_pct": 0.12,
            "scalp_max_hold_sec": 600, "scalp_max_trades_per_day": 8,
            "scalp_breakout_sec": 120, "scalp_trend_sec": 1800, "scalp_min_imbalance": 1.3,
            "scalp_cooldown_sec": 120, "scalp_max_spread_pct": 0.04,
            "scalp_min_tp_ticks": 4, "scalp_min_sl_ticks": 2,
            "scalp_trend_hold": True, "scalp_max_adds": 0, "scalp_add_trigger_pct": 0.3, "scalp_add_ratio": 0.5,
            "scalp_vol_window_min": 0,
            "scalp_breakout_min_ticks": 3, "scalp_min_range_ticks": 4, "scalp_max_chase_pct": 0.1,
            "scalp_fast_sec": 10, "scalp_slow_sec": 120, "scalp_window_sec": 120, "scalp_reversion_z": 2.0,
            "scalp_trail_activate_pct": 0.15, "scalp_trend_hold_mult": 4.0,
            "scalp_max_consecutive_losses": 2, "scalp_pause_after_losses_sec": 1200,
        },
    ),
    Preset(
        key="balanced",
        label="균형형",
        summary="기본값. 1분 고가 돌파, 15분 추세 확인",
        inspired_by="단기 모멘텀 돌파 (기본 설정)",
        values={
            "kill_switch_loss_pct": 3.0,
            "review_cooldown_sec": 300,
            "rsi_buy_threshold": 30.0, "min_order_interval_sec": 60, "max_buys_per_stock_per_day": 3,
            "scalp_mode": "momentum",
            "scalp_take_profit_pct": 0.25, "scalp_stop_loss_pct": 0.15, "scalp_trailing_pct": 0.10,
            "scalp_max_hold_sec": 300, "scalp_max_trades_per_day": 30,
            "scalp_breakout_sec": 60, "scalp_trend_sec": 900, "scalp_min_imbalance": 1.0,
            "scalp_cooldown_sec": 15, "scalp_max_spread_pct": 0.04,
            "scalp_min_tp_ticks": 3, "scalp_min_sl_ticks": 2,
            "scalp_trend_hold": True, "scalp_max_adds": 0, "scalp_add_trigger_pct": 0.15, "scalp_add_ratio": 0.5,
            "scalp_vol_window_min": 0,
            "scalp_breakout_min_ticks": 2, "scalp_min_range_ticks": 0, "scalp_max_chase_pct": 0.1,
            "scalp_fast_sec": 10, "scalp_slow_sec": 60, "scalp_window_sec": 120, "scalp_reversion_z": 2.0,
            "scalp_trail_activate_pct": 0.10, "scalp_trend_hold_mult": 6.0,
            "scalp_max_consecutive_losses": 3, "scalp_pause_after_losses_sec": 600,
        },
    ),
    Preset(
        key="aggressive",
        label="공격형",
        summary="짧은 돌파에 자주 진입, 작게 먹고 빨리 청산",
        inspired_by="고빈도 모멘텀 스캘핑 (호가 잔량 추종)",
        values={
            "kill_switch_loss_pct": 3.0,
            "review_cooldown_sec": 120,
            "rsi_buy_threshold": 35.0, "min_order_interval_sec": 30, "max_buys_per_stock_per_day": 5,
            "scalp_mode": "momentum",
            "scalp_take_profit_pct": 0.20, "scalp_stop_loss_pct": 0.12, "scalp_trailing_pct": 0.08,
            "scalp_max_hold_sec": 180, "scalp_max_trades_per_day": 60,
            "scalp_breakout_sec": 30, "scalp_trend_sec": 600, "scalp_min_imbalance": 0.8,
            "scalp_cooldown_sec": 5, "scalp_max_spread_pct": 0.04,
            "scalp_min_tp_ticks": 3, "scalp_min_sl_ticks": 2,
            "scalp_trend_hold": True, "scalp_max_adds": 1, "scalp_add_trigger_pct": 0.12, "scalp_add_ratio": 0.5,
            "scalp_vol_window_min": 0,
            "scalp_breakout_min_ticks": 2, "scalp_min_range_ticks": 4, "scalp_max_chase_pct": 0.2,
            "scalp_fast_sec": 5, "scalp_slow_sec": 30, "scalp_window_sec": 120, "scalp_reversion_z": 2.0,
            "scalp_trail_activate_pct": 0.08, "scalp_trend_hold_mult": 4.0,
            "scalp_max_consecutive_losses": 4, "scalp_pause_after_losses_sec": 300,
        },
    ),
    Preset(
        key="trend",
        label="추세추종",
        summary="5분 고가 돌파 후 오래 보유, 수익은 트레일링으로 끝까지",
        inspired_by="터틀 트레이딩 (돈치안 채널 돌파 + 추세 보유)",
        values={
            "kill_switch_loss_pct": 3.0,
            "review_cooldown_sec": 600,
            "rsi_buy_threshold": 30.0, "min_order_interval_sec": 300, "max_buys_per_stock_per_day": 2,
            "scalp_mode": "momentum",
            "scalp_take_profit_pct": 0.8, "scalp_stop_loss_pct": 0.25, "scalp_trailing_pct": 0.20,
            "scalp_max_hold_sec": 1800, "scalp_max_trades_per_day": 10,
            "scalp_breakout_sec": 300, "scalp_trend_sec": 3600, "scalp_min_imbalance": 0.0,
            "scalp_cooldown_sec": 60, "scalp_max_spread_pct": 0.1,
            "scalp_min_tp_ticks": 5, "scalp_min_sl_ticks": 3,
            "scalp_trend_hold": True, "scalp_max_adds": 2, "scalp_add_trigger_pct": 0.25, "scalp_add_ratio": 0.5,
            "scalp_vol_window_min": 0,
            "scalp_breakout_min_ticks": 3, "scalp_min_range_ticks": 0, "scalp_max_chase_pct": 0.2,
            "scalp_fast_sec": 20, "scalp_slow_sec": 120, "scalp_window_sec": 120, "scalp_reversion_z": 2.0,
            "scalp_trail_activate_pct": 0.3, "scalp_trend_hold_mult": 8.0,
            "scalp_max_consecutive_losses": 3, "scalp_pause_after_losses_sec": 900,
        },
    ),
    Preset(
        key="reversion",
        label="평균회귀",
        summary="급락 후 반등을 사서 평균으로 돌아오면 청산",
        inspired_by="코너스 RSI(2) · 볼린저 밴드 되돌림",
        values={
            "kill_switch_loss_pct": 3.0,
            "review_cooldown_sec": 300,
            "rsi_buy_threshold": 20.0, "min_order_interval_sec": 120, "max_buys_per_stock_per_day": 2,
            "scalp_mode": "reversion",
            "scalp_take_profit_pct": 0.20, "scalp_stop_loss_pct": 0.20, "scalp_trailing_pct": 0.0,
            "scalp_max_hold_sec": 240, "scalp_max_trades_per_day": 30,
            "scalp_breakout_sec": 60, "scalp_trend_sec": 900, "scalp_min_imbalance": 0.0,
            "scalp_cooldown_sec": 30, "scalp_max_spread_pct": 0.03,
            "scalp_min_tp_ticks": 3, "scalp_min_sl_ticks": 3,
            "scalp_trend_hold": False, "scalp_max_adds": 0, "scalp_add_trigger_pct": 0.15, "scalp_add_ratio": 0.5,
            "scalp_vol_window_min": 0,
            "scalp_breakout_min_ticks": 1, "scalp_min_range_ticks": 0, "scalp_max_chase_pct": 0.0,
            "scalp_fast_sec": 10, "scalp_slow_sec": 60, "scalp_window_sec": 120, "scalp_reversion_z": 2.5,
            "scalp_trail_activate_pct": 0.10, "scalp_trend_hold_mult": 6.0,
            "scalp_max_consecutive_losses": 3, "scalp_pause_after_losses_sec": 600,
        },
    ),
    Preset(
        key="inverse_pair",
        label="양방향(인버스)",
        summary="정방향·인버스 짝 운용용. 저가 ETF 호가 폭에 맞춤",
        inspired_by="롱/인버스 스위칭 (방향 추종)",
        values={
            "kill_switch_loss_pct": 3.0,
            "review_cooldown_sec": 300,
            "rsi_buy_threshold": 30.0, "min_order_interval_sec": 60, "max_buys_per_stock_per_day": 3,
            "scalp_mode": "momentum",
            "scalp_take_profit_pct": 0.30, "scalp_stop_loss_pct": 0.20, "scalp_trailing_pct": 0.10,
            "scalp_max_hold_sec": 600, "scalp_max_trades_per_day": 20,
            "scalp_breakout_sec": 90, "scalp_trend_sec": 900, "scalp_min_imbalance": 1.0,
            "scalp_cooldown_sec": 30, "scalp_max_spread_pct": 0.25,
            "scalp_min_tp_ticks": 3, "scalp_min_sl_ticks": 3,
            "scalp_trend_hold": True, "scalp_max_adds": 0, "scalp_add_trigger_pct": 0.3, "scalp_add_ratio": 0.5,
            "scalp_vol_window_min": 0,
            "scalp_breakout_min_ticks": 2, "scalp_min_range_ticks": 4, "scalp_max_chase_pct": 0.1,
            "scalp_fast_sec": 10, "scalp_slow_sec": 60, "scalp_window_sec": 120, "scalp_reversion_z": 2.0,
            "scalp_trail_activate_pct": 0.10, "scalp_trend_hold_mult": 6.0,
            "scalp_max_consecutive_losses": 3, "scalp_pause_after_losses_sec": 600,
        },
    ),
]

_BY_KEY = {p.key: p for p in PRESETS}


def get_preset(key: str) -> Preset:
    """key 로 프리셋을 찾는다.

    Raises:
        KeyError: 알 수 없는 key.
    """
    try:
        return _BY_KEY[key]
    except KeyError:
        raise KeyError(f"알 수 없는 프리셋: {key}") from None


def apply_preset(settings: BotSettings, key: str) -> BotSettings:
    """프리셋 값을 덮어쓴 새 설정 (나머지 필드는 그대로)

    돈의 크기·관심종목·짝·전략·검토기는 프리셋에 없으므로 그대로 남는다. 저장·계좌별 검사는 호출자 몫.

    Args:
        settings: 바탕 설정 (바꾸지 않는다).
        key: 프리셋 key.

    Returns:
        validate() 를 통과한 새 설정.

    Raises:
        KeyError: 알 수 없는 key.
        SettingsError: 덮어쓴 결과가 규칙을 어길 때.
    """
    return replace(settings, **get_preset(key).values).validate()


def fill_late_preset_fields(data: Dict[str, Any]) -> Optional[str]:
    """LATE_PRESET_FIELDS 가 빠진 예전 설정 dict 를, 나머지 프리셋 필드가 똑같은 프리셋 값으로 채운다 (제자리 수정)

    빠진 필드를 기본값(=균형형)으로 채우면 예전에 다른 프리셋을 저장한 사용자가 그 프리셋과 균형형이 섞인 값으로
    돌게 된다. 일치하는 프리셋이 없으면(사용자 정의) 기본값 그대로 둔다.

    Args:
        data: 설정 파일에서 읽은 dict.

    Returns:
        채운 프리셋 key, 채우지 않았으면 None.
    """
    missing = LATE_PRESET_FIELDS - set(data)
    if not missing:
        return None
    try:
        saved = BotSettings.from_dict({k: v for k, v in data.items() if k in PRESET_FIELDS})
    except Exception:  # noqa: BLE001 - 형식 오류는 load 의 from_dict 가 다시 알린다
        return None
    for p in PRESETS:
        if all(getattr(saved, k) == v for k, v in p.values.items()
               if k not in LATE_PRESET_FIELDS and k not in REVISED_PRESET_FIELDS):
            data.update({k: p.values[k] for k in missing})
            logger.info("예전 설정 파일: 새 세부 조정 필드 %d개를 '%s' 프리셋 값으로 채움", len(missing), p.label)
            return p.key
    return None


def preset_scalp_params(key: str, base: "ScalpParams") -> "ScalpParams":
    """ScalpParams 에 프리셋의 초단타 값만 덮어쓴다 (주문 금액 등 나머지는 base 그대로 - 재생 비교용)

    BotSettings() 기본값 전체를 덮어쓰면 --profile real 의 주문 금액이 기본값으로 바뀌므로 이 함수를 쓴다.

    Args:
        key: 프리셋 key.
        base: 바탕 파라미터 (보통 저장된 설정의 scalp_params()).

    Returns:
        새 ScalpParams.

    Raises:
        KeyError: 알 수 없는 key.
    """
    values = get_preset(key).values
    return replace(base, **{SCALP_FIELD_MAP[k]: v for k, v in values.items() if k in SCALP_FIELD_MAP})


SHADOW_CURRENT = "current"  # 섀도 매매에서 '현재 운영 설정' 변형의 이름
# 현재 설정에서 청산 폭 방식만 바꾼 변형 (고정 % ↔ 변동성 폭) - 같은 틱으로 두 방식을 비교해 근거를 쌓는다
SHADOW_VOL = "current_vol"
SHADOW_FIXED = "current_fixed"
SHADOW_VOL_WINDOW_MIN = 5  # 현재 설정이 고정 % 일 때 비교 변형이 쓰는 변동성 폭 기간(분)
# 진입 금지 구간(2026-10-21 삭제) 비교 변형 - 지금은 만들지 않고, 지난 섀도 기록의 보고서 라벨에만 쓴다
LEGACY_LABELS = {
    "current_allday": "현재 설정 + 종일 진입(가상)",
    "current_window": "현재 설정 + 진입 금지 09:30-11:00(가상)",
}
# 현재 설정에서 스테이지 1 국면 판단만 바꾼 변형 (켜짐 → 끔 / 꺼짐 → 기본 기준으로 켬)
SHADOW_NOREGIME = "current_noregime"
SHADOW_REGIME = "current_regime"
SHADOW_DEFAULT_REGIME = {"regime_day_pct": 1.0, "regime_hour_pct": 0.5, "regime_exit": True}
# 현재 설정에서 돌파 진입 필터(돌파 폭·구간 폭·추격 한도)만 바꾼 변형 (켜짐 → 끔 / 꺼짐 → 기본값으로 켬)
SHADOW_NOFILTER = "current_nofilter"
SHADOW_FILTER = "current_filter"
SHADOW_NO_FILTERS = {"breakout_min_ticks": 1, "min_range_ticks": 0, "max_chase_pct": 0.0}
# '켬' 변형은 설정 기본값을 쓴다 (기본값이 바뀌면 같이 바뀌게)
SHADOW_DEFAULT_FILTERS = {SCALP_FIELD_MAP[k]: getattr(BotSettings(), k)
                          for k in ("scalp_breakout_min_ticks", "scalp_min_range_ticks", "scalp_max_chase_pct")}
# 현재 설정에서 시장 스탠스만 바꾼 변형 (켜짐 → 끔 / 꺼짐 → 켬, 2026-10-29) - 매일 켬/끔 비교를 쌓는다
SHADOW_NOSTANCE = "current_nostance"
SHADOW_STANCE = "current_stance"


def shadow_variants(base: "ScalpParams") -> Dict[str, "ScalpParams"]:
    """섀도(가상) 매매 변형: 현재 운영 설정 + 폭 방식·국면·진입 필터·시장 스탠스를 하나씩 바꾼 현재 설정 + 모든 프리셋
    (주문 금액·호가 비용 상한·시장 스탠스 등 프리셋 밖 값은 base 그대로 - 같은 조건으로 비교)

    Args:
        base: 현재 운영 초단타 파라미터 (main.SCALP_PARAMS).

    Returns:
        {SHADOW_CURRENT: base, SHADOW_VOL 또는 SHADOW_FIXED: 폭 방식을 바꾼 base,
        SHADOW_NOREGIME 또는 SHADOW_REGIME: 1단계 국면을 바꾼 base,
        SHADOW_NOFILTER 또는 SHADOW_FILTER: 돌파 진입 필터를 바꾼 base (momentum 일 때만),
        SHADOW_NOSTANCE 또는 SHADOW_STANCE: 시장 스탠스를 바꾼 base,
        프리셋 key: 프리셋 값을 덮어쓴 파라미터, ...} (순서 유지).
    """
    out: Dict[str, "ScalpParams"] = {SHADOW_CURRENT: base}
    if base.vol_window_min > 0:
        out[SHADOW_FIXED] = replace(base, vol_window_min=0)
    else:
        out[SHADOW_VOL] = replace(base, vol_window_min=SHADOW_VOL_WINDOW_MIN)
    if base.regime_day_pct > 0 or base.regime_hour_pct > 0:
        out[SHADOW_NOREGIME] = replace(base, regime_day_pct=0.0, regime_hour_pct=0.0)
    else:
        out[SHADOW_REGIME] = replace(base, **SHADOW_DEFAULT_REGIME)
    if base.mode != "momentum":
        pass  # 돌파 필터는 momentum 에서만 작동 - reversion 에서는 current 와 똑같은 변형이 된다
    elif base.breakout_min_ticks > 1 or base.min_range_ticks > 0 or base.max_chase_pct > 0:
        out[SHADOW_NOFILTER] = replace(base, **SHADOW_NO_FILTERS)
    else:
        out[SHADOW_FILTER] = replace(base, **SHADOW_DEFAULT_FILTERS)
    if base.stance:
        out[SHADOW_NOSTANCE] = replace(base, stance=False)
    else:
        out[SHADOW_STANCE] = replace(base, stance=True)
    for p in PRESETS:
        out[p.key] = preset_scalp_params(p.key, base)
    return out


def variant_label(key: str) -> str:
    """섀도 변형 이름 → 화면 표시 이름 (현재 설정·프리셋 라벨, 모르면 key 그대로)."""
    if key == SHADOW_CURRENT:
        return "현재 설정(가상)"
    if key == SHADOW_VOL:
        return "현재 설정 + 변동성 폭(가상)"
    if key == SHADOW_FIXED:
        return "현재 설정 + 고정 폭(가상)"
    if key == SHADOW_NOREGIME:
        return "현재 설정 + 1단계 국면 끔(가상)"
    if key == SHADOW_REGIME:
        return "현재 설정 + 1단계 국면 켬(가상)"
    if key == SHADOW_NOFILTER:
        return "현재 설정 + 진입 필터 끔(가상)"
    if key == SHADOW_FILTER:
        return "현재 설정 + 진입 필터 켬(가상)"
    if key == SHADOW_NOSTANCE:
        return "현재 설정 + 시장 스탠스 끔(가상)"
    if key == SHADOW_STANCE:
        return "현재 설정 + 시장 스탠스 켬(가상)"
    if key in LEGACY_LABELS:
        return LEGACY_LABELS[key]
    p = _BY_KEY.get(key)
    return p.label if p else key


def match_preset(settings: BotSettings) -> Optional[str]:
    """현재 설정이 어느 프리셋과 똑같으면 그 key, 아니면 None (사용자 정의)

    Args:
        settings: 비교할 설정 (프리셋 필드만 비교).

    Returns:
        처음 일치하는 프리셋 key 또는 None.
    """
    for p in PRESETS:
        if all(getattr(settings, k) == v for k, v in p.values.items()):
            return p.key
    return None
