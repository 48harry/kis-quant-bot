"""
초단타(스캘핑) 엔진 - 초 단위 틱으로 진입·청산을 판단한다.

엔진은 주문을 직접 내지 않는다. on_tick() 이 BUY/SELL 결정을 돌려주면 호출부가 주문하고,
결과를 confirm_buy()/confirm_sell()/order_failed() 로 알려준다. 그래서 실시간 봇과 과거 틱
재생(scripts/scalp_backtest.py)이 같은 코드로 동작한다.

진입 (long only - 현금 계좌는 공매도 불가)
    momentum : 가격이 직전 breakout_sec 초 최고가를 breakout_min_ticks 칸 이상 넘고, 빠른 EMA > 느린 EMA,
               매수잔량/매도잔량 >= min_imbalance. 선택: 직전 구간 고저폭 >= min_range_ticks 칸(좁은 박스의
               1칸 돌파 배제), 가격이 추세선보다 max_chase_pct% 이상 위면 추격 매수 안 함
    reversion: 가격이 window_sec 평균보다 reversion_z 표준편차 이상 낮고, 직전 틱보다 올라 반등 확인
청산 (먼저 걸리는 것)
    익절 take_profit_pct / 손절 stop_loss_pct / 트레일링(고점 대비 trailing_pct, 수익 trail_activate_pct 이상일 때)
    / 보유시간 max_hold_sec / 되돌림 목표(reversion: 평균 회복) / 장 마감 정리 flatten_at
    추세 보유(trend_hold): 수익 중이고 가격이 오르는 추세선 위면 고정 익절·보유시간으로 팔지 않고 트레일링으로만
    판다 (보유시간 × trend_hold_mult 까지). 오르는 중에 5분마다 팔고 더 비싸게 다시 사며 비용만 쌓이던 문제 대응.
추가매수 (피라미딩, 터틀식)
    보유 중 평균단가 대비 add_trigger_pct(최소 3칸) 이상 수익 + 새 고가 돌파 + 추세 유지일 때 max_adds 회까지.
    수량은 직전 매수의 add_ratio 배로 줄여 가고, 종목 보유 금액은 max_position_amount 이하.
    추가 뒤에는 전체 손절선을 본전(평균단가 + 왕복 수수료)으로 올린다 - 평균단가가 올라가 작은 되돌림에
    전체가 손실로 바뀌는 것을 막는다.
    변동성 폭(vol_window_min > 0): 폭 = 최근 N분 평균 1분 고저폭 × 배수. 한국장은 장 초반 1분 폭이 한낮의 약 2.5배라
    고정 % 는 초반엔 흔들림에 손절되고 한낮엔 익절에 닿지 않는다. 고저폭이 준비되기 전에는 고정 % 를 쓴다.
    폭은 호가 단위로 하한을 둔다 (min_tp_ticks·min_sl_ticks). 저가 종목(인버스 ETF 등)은 호가 1칸이
    0.1~0.2% 라 % 고정 폭으로는 익절이 비용보다 작고 손절이 1칸 흔들림에 걸린다. 넓어진 만큼 보유시간도
    (익절 배율)^2 로 늘린다(확산 가정, 최대 4배). 폭은 진입 시점에 고정해 Position 에 둔다.
안전장치
    하루 거래 횟수 max_trades_per_day, 청산 후 cooldown_sec, 연속 손실 max_consecutive_losses 회면(0 = 끔)
    pause_after_losses_sec 동안 진입 중지, no_entry_after 이후 신규 진입 금지,
    호가 1칸 비용이 max_tick_pct 를 넘는 종목 진입 금지
시장 스탠스 (stance, 엔진 기본 꺼짐 - 운영 설정이 켠다. 규칙은 strategies/market_stance.py)
    호출부가 기준 종목(1단계 시장 국면과 같은 종목)의 전일 종가 대비 등급을 `market_stance` 로 넣으면 신규 진입 1회 금액에
    등급 배율을 곱하고(최소 1주) 급락이면 신규 진입·추가매수를 막는다. 엔진은 전일 종가(`set_prev_close`)를 받으면 자기
    가격으로도 등급(`stance`)을 계산한다 - 기준 종목 엔진의 이 값을 호출부가 다른 종목에 넣는다. 기준 종목 자신은
    호출부가 `self_stance` 를 켜 그 틱에 계산한 자기 등급을 쓴다(한 틱 앞의 값으로 진입하지 않게).
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from typing import Any, Deque, Dict, List, Literal, Optional, Tuple

from strategy_builder.core.ticks import etf_tick_size
from strategy_builder.strategies.market_stance import MarketStance, classify


@dataclass
class ScalpParams:
    """초단타 엔진 파라미터 (신호·청산·추가매수·한도·비용).

    운영 값은 `BotSettings` 가 만들어 넘기고, 재생 백테스트는 프리셋·그리드로 덮어쓴다.
    % 단위 필드는 퍼센트 값(0.25 = 0.25%)이다. 초 단위 필드는 틱 시각(epoch 초) 차이로 비교한다.
    """

    mode: Literal["momentum", "reversion"] = "momentum"
    # 신호
    fast_sec: float = 10.0  # 빠른 EMA 시정수(초)
    slow_sec: float = 60.0  # 느린 EMA 시정수(초) - 이만큼 틱이 쌓여야 매매 시작
    breakout_sec: float = 60.0  # momentum: 직전 N초 최고가 돌파
    # momentum: 돌파 폭 하한(호가 칸). 1 = 고가보다 1칸만 높아도 돌파. 9/30 실틱에서 1칸 돌파(44%)가 거래당 가장 나빴다
    breakout_min_ticks: int = 1
    min_range_ticks: int = 0  # momentum: 직전 N초 고저폭 하한(칸, 0 = 끔) - 좁은 박스의 1칸 돌파는 잡음
    # momentum 신규 진입: 가격이 추세 EMA 보다 이 % 이상 위면 추격 매수 안 함 (0 = 끔, 추가매수에는 적용 안 함)
    max_chase_pct: float = 0.0
    min_imbalance: float = 1.0  # momentum: 매수잔량/매도잔량 하한 (0 이면 미사용)
    window_sec: float = 120.0  # reversion: 평균·표준편차 창
    reversion_z: float = 2.0  # reversion: 평균 대비 -z 표준편차 이하
    max_spread_pct: float = 0.1  # 매도1-매수1 스프레드 상한(%) - 넓으면 진입 안 함
    trend_sec: float = 900.0  # 추세 필터: 가격이 이 시정수 EMA 위일 때만 진입 (0 이면 미사용)
    # 청산 (%)
    take_profit_pct: float = 0.25
    stop_loss_pct: float = 0.15
    trailing_pct: float = 0.10
    trail_activate_pct: float = 0.10
    max_hold_sec: float = 300.0
    min_tp_ticks: int = 3  # 익절 폭 하한(호가 칸) - 매도 체결 1칸 손해 + 수수료를 넘기려면 최소 3칸
    min_sl_ticks: int = 2  # 손절 폭 하한(호가 칸) - 1칸 흔들림에 손절되지 않게
    trend_hold: bool = True  # 추세 중(수익·추세선 위·추세 상승) 고정 익절·보유시간 청산 대신 트레일링으로만
    trend_hold_mult: float = 6.0  # 추세 보유 시 보유시간 상한 = max_hold_sec × 이 값
    # 변동성 폭: 최근 N분 평균 1분 고저폭(%) × 배수로 익절·손절·트레일 폭을 정한다 (0 = 끔, 고정 % 사용).
    # 장 초반엔 넓어지고 한낮엔 좁아진다. 각 폭은 해당 % 설정의 VOL_BAND 배 범위, 호가 칸 하한은 그대로
    vol_window_min: int = 0
    vol_tp_mult: float = 3.0
    vol_sl_mult: float = 2.0
    vol_trail_mult: float = 1.0
    # 추가매수
    max_adds: int = 0  # 포지션당 추가매수 횟수 (0 = 끔, 추세추종·공격형 프리셋에서 켬)
    add_trigger_pct: float = 0.15  # 평균단가 대비 이만큼(최소 3칸) 수익일 때만 추가
    add_ratio: float = 0.5  # 추가 수량 = 직전 매수 수량 × 비율 (최소 1주)
    max_position_amount: int = 0  # 종목 보유 금액 상한(원). 0 = 1회 매수 금액의 2배
    # 한도
    order_amount: int = 1_000_000  # 1회 매수 금액(원) → 수량 = floor(금액/가격), 최소 1주
    max_trades_per_day: int = 30  # 종목당 하루 진입 횟수
    cooldown_sec: float = 15.0
    max_consecutive_losses: int = 3  # 연속 손실 이 횟수면 pause_after_losses_sec 동안 진입 중지 (0 = 끔)
    pause_after_losses_sec: float = 600.0
    no_entry_after: str = "15:10"
    # 호가 1칸이 가격의 이 % 를 넘으면 신규 진입·추가매수 안 함 (0 = 끔). 시장가 왕복에 1칸을 내주므로 1칸이
    # 신호가 벌어 주는 폭(분봉 20일 점검에서 0.01% 안팎)보다 훨씬 크면 기대값이 음이다 - 저가 인버스(0.1~0.2%)
    max_tick_pct: float = 0.0
    # 스테이지 1 국면 판단 (모든 프리셋 공통, 0 = 끔): 시가 대비 -regime_day_pct% 이하(일간 하락) 또는 60분 전 대비
    # -regime_hour_pct% 이하(시간 하락)면 하락 국면 - 신규 진입·추가매수를 막는다. 기준의 절반까지 회복해야 풀린다
    regime_day_pct: float = 0.0
    regime_hour_pct: float = 0.0
    regime_exit: bool = False  # 하락 국면에 들어설 때 손실 중인 보유분을 청산
    # 시장 스탠스 (strategies/market_stance.py): 호출부가 넣는 기준 종목 등급(`market_stance`)으로 신규 진입 1회 금액에
    # 배율을 곱하고 급락이면 신규 진입·추가매수를 막는다. False 면 엔진은 등급을 계산만 하고 쓰지 않는다
    stance: bool = False
    flatten_at: str = "15:20"
    # 비용 (재생 손익 계산용, %)
    commission_pct: float = 0.015  # 편도 수수료
    sell_tax_pct: float = 0.0  # 매도 거래세 (ETF 0, 주식 약 0.18~0.2)

    def to_dict(self) -> Dict[str, Any]:
        """필드 이름 → 값 dict (로그·대시보드·백테스트 출력용).

        Returns:
            `dataclasses.asdict` 결과.
        """
        return asdict(self)


@dataclass
class ScalpDecision:
    """엔진이 호출부에 돌려주는 주문 결정. 엔진은 직접 주문하지 않는다.

    호출부는 주문 뒤 결과를 반드시 `confirm_buy`/`confirm_sell`/`order_failed` 중 하나로 알려야 한다
    (결정과 함께 엔진의 `pending` 이 세워져 그 전까지 새 결정이 나오지 않음). 추가매수도 action="BUY" 다.

    Attributes:
        action: "BUY"(신규·추가매수) 또는 "SELL"(전량 청산).
        qty: 주문 수량(주).
        price: 결정 시점 틱 가격(시장가 주문 기준가, 체결가 아님).
        reason: 사람이 읽는 진입·청산 사유.
    """

    action: Literal["BUY", "SELL"]
    qty: int
    price: float
    reason: str


@dataclass
class ExitTargets:
    """진입 시점에 고정하는 청산 폭 (설정 % 와 호가 칸 하한 중 큰 값, 모두 % 단위).

    Attributes:
        tp_pct: 익절 폭.
        sl_pct: 손절 폭.
        trail_pct: 트레일링 폭(고점 대비). 0 이면 트레일링 없음.
        trail_activate_pct: 트레일링 발동 수익률.
        max_hold_sec: 보유시간 상한(초).
        tick_pct: 진입가 기준 호가 1칸의 %.
        vol_pct: 폭 계산에 쓴 평균 1분 고저폭(%). 고정 % 를 썼으면 None.
        trend_hold_sec: 추세 보유 시 보유시간 상한(초, max_hold_sec × trend_hold_mult). None 이면 현재 설정으로 계산.
    """

    tp_pct: float
    sl_pct: float
    trail_pct: float
    trail_activate_pct: float
    max_hold_sec: float
    tick_pct: float
    vol_pct: Optional[float] = None
    trend_hold_sec: Optional[float] = None


@dataclass
class Position:
    """엔진이 추적하는 자기 매수 포지션 (계좌 전체 보유분이 아님).

    매도 수량은 이 qty 를 쓴다(잔고 캐시 지연 회피). 계좌와는 `ScalpEngine.reconcile` 로 하향만 맞춘다.
    """

    qty: int
    entry: float  # 평균단가
    entry_ts: float
    peak: float
    targets: Optional[ExitTargets] = None
    adds: int = 0  # 추가매수 횟수
    last_lot: int = 0  # 직전 매수 수량
    last_add_ts: float = 0.0
    stop_floor: Optional[float] = None  # 추가매수 후 전체 손절선(가격)
    low: Optional[float] = None  # 보유 중 최저가 (MAE 기록용, None 이면 평균단가로 본다)


@dataclass
class Trade:
    """청산 1건 기록. 손익은 확인 가격(현재가·호가) 체결 가정의 추정치이며 수수료·거래세를 뺀다.

    mfe_pct·mae_pct 는 보유 중 최고가·최저가(청산가 포함)의 평균단가 대비 %(비용 제외)다. 익절·손절 폭을
    데이터로 정하는 데 쓴다 - 예: 손실 거래의 MFE 가 익절 폭 근처면 익절이 너무 멀다.
    """

    entry_ts: float
    exit_ts: float
    qty: int
    entry: float
    exit: float
    reason: str
    gross_pct: float
    net_pct: float
    pnl: float  # 비용 차감 원화 손익
    mfe_pct: float = 0.0  # 최대 유리 이동 (보유 중 최고 수익률)
    mae_pct: float = 0.0  # 최대 불리 이동 (보유 중 최저 수익률, 보통 음수)


_clock_cache: Tuple[int, str, str] = (-1, "", "")


def _clock(ts: float) -> Tuple[str, str]:
    """(YYYYMMDD, HH:MM) - 같은 분 안에서는 다시 계산하지 않는다

    모듈 전역 캐시라 스레드 간 공유되지만, 튜플 통째 교체라 읽는 쪽이 섞인 값을 보지 않는다.

    Args:
        ts: epoch 초 (로컬 시각으로 해석).

    Returns:
        (날짜 "YYYYMMDD", 시각 "HH:MM").
    """
    global _clock_cache
    minute = int(ts // 60)
    if _clock_cache[0] != minute:
        dt = datetime.fromtimestamp(ts)
        _clock_cache = (minute, dt.strftime("%Y%m%d"), dt.strftime("%H:%M"))
    return _clock_cache[1], _clock_cache[2]


def _hhmm(ts: float) -> str:
    """epoch 초 → "HH:MM" (no_entry_after·flatten_at 과 문자열 비교용)."""
    return _clock(ts)[1]


ADD_MIN_TICKS = 3  # 추가매수 수익 조건 하한(호가 칸)
# 변동성 폭은 해당 % 설정의 이 배수 범위로 제한한다: 조용한 분에 폭이 비용보다 작아지거나, 급변 분에 손절이
# 과도하게 넓어지는 것 방지
VOL_BAND = (0.5, 3.0)
VOL_MIN_BAR_TICKS = 3  # 틱이 이보다 적은 1분 봉은 고저폭이 0 에 가까워 평균에서 뺀다
VOL_MAX_BARS = 61  # 보관하는 1분 봉 수 (vol_window_min 최대 60 + 진행 중 1)
REGIME_LOOKBACK_MIN = 60  # 시간 하락 판단: 이 분 전 가격 대비
REGIME_KEEP_MIN = 90  # 분별 가격 보관 (중간에 빈 분이 있어도 60분 전 값을 찾도록 여유)
REGIME_RELEASE = 0.5  # 하락 국면은 기준의 이 배수까지 회복해야 풀린다 (경계에서 켜졌다 꺼졌다 반복 방지)


# 호가 단위 규칙은 strategy_builder.core.ticks 한 곳에 (주문가 반올림과 공유)


def _fmt_left(sec: float) -> str:
    """남은 초를 "N분 M초"/"M초" 로 (대기 사유 표시용, 음수는 0)."""
    sec = max(0, int(round(sec)))
    return f"{sec // 60}분 {sec % 60}초" if sec >= 60 else f"{sec}초"


@dataclass
class ScalpEngine:
    """종목 1개의 초단타 판단기 (순수 로직, 네트워크·주문 없음).

    계약:
        - `on_tick` 은 결정(`ScalpDecision`)만 돌려주고 주문하지 않는다. 결정과 함께 `pending`
          ("BUY"/"ADD"/"SELL")을 세우며, 호출부가 `confirm_buy`/`confirm_sell`/`order_failed` 로
          결과를 알릴 때까지 새 결정을 내지 않는다. 주문 처리 중 예외가 나도 호출부는 `order_failed`
          로 `pending` 을 풀어야 한다(안 풀면 그 종목과 짝 종목이 세션 내내 멈춤).
        - 실시간 봇과 `scripts/scalp_backtest.py` 재생이 같은 인스턴스 규칙을 쓰므로 진입·청산 규칙은
          여기에만 둔다.
        - 실시간에서는 종목별 워커 스레드(`SignalClient.on_tick`)가 부르고, 짝 종목 스레드가
          `position`/`pending` 을 읽기만 한다.

    Attributes:
        params: 파라미터. 운영 중 교체될 수 있어 매 틱 읽는다.
        position: 엔진이 추적하는 포지션 (없으면 None).
        pending: 결과 대기 중인 주문 종류 ("BUY"/"ADD"/"SELL") 또는 None.
        trades: 청산 기록 (세션 누적).
        trades_today: 오늘 신규 진입 횟수 (추가매수 제외).
        last_block: 진입하지 않은 최근 이유 (대시보드 표시용).
        stance: 전일 종가가 있으면 자기 가격으로 계산한 시장 스탠스 (09:00 이후, 없으면 None).
        market_stance: 호출부가 넣는 기준 종목의 시장 스탠스 - 적용은 이것만 본다(`params.stance` 일 때).
        self_stance: True 면 `market_stance` 를 주입받지 않고 매 틱 자기 `stance` 로 둔다 (시장 기준 종목 자신 - 호출부가 정함).
    """

    params: ScalpParams = field(default_factory=ScalpParams)

    def __post_init__(self) -> None:
        """틱·지표·포지션·일일 카운터 상태를 초기화한다."""
        self._ticks: Deque[Tuple[float, float]] = deque()
        # 마지막으로 버린 틱 시각 - 이보다 뒤만 빠짐없이 남아 있다 (창이 길어진 설정 변경 직후 잘린 창 판단 방지)
        self._ticks_cut: Optional[float] = None
        self._ema_fast: Optional[float] = None
        self._ema_slow: Optional[float] = None
        self._ema_trend: Optional[float] = None
        self._trend_hist: Deque[Tuple[float, float]] = deque()  # (ts, 추세 EMA) - 기울기 계산용
        self._last_ts: Optional[float] = None
        self._first_ts: Optional[float] = None
        self._prev_price: Optional[float] = None
        # 최근 스프레드들 - 최소값 = 호가 단위 추정. 이상 호가 하나가 세션 내내 남지 않게 최근 것만 본다
        self._spreads: Deque[float] = deque(maxlen=300)
        # 실시간 틱으로 만든 1분 봉 [분 번호, 고가, 저가, 틱 수] - 변동성 폭용 (seed 의 1분 종가는 고저가 없어 제외)
        self._bars: Deque[List[float]] = deque(maxlen=VOL_MAX_BARS)
        # 스테이지 1 국면: 오늘 시가, 분별 마지막 가격(60분 비교용, seed 분봉 포함), 하락 상태(히스테리시스)
        self._day_open: Optional[float] = None
        self._given_open: Optional[Tuple[str, float]] = None  # set_day_open 으로 받은 (날짜, 시가) - 날짜 초기화 뒤에도 유지
        self._minute_px: Deque[Tuple[int, float]] = deque(maxlen=REGIME_KEEP_MIN)
        self._down_day = False
        self._down_hour = False
        self.regime: Optional[str] = None  # 종목 자체 하락 국면 사유 (없으면 None) - 짝·시장 기준으로 다른 종목이 읽음
        self.market_regime: Optional[str] = None  # 호출부가 넣는 시장 기준 종목의 하락 국면 사유
        # 시장 스탠스: 전일 종가(set_prev_close 로 받은 (날짜, 값) 은 날짜 초기화 뒤에도 유지), 자기 가격으로 계산한 값
        # (기준 종목이면 호출부가 이것을 다른 종목에 넣는다), 호출부가 넣는 기준 종목의 값 - 적용은 이것만 본다
        self._prev_close: Optional[float] = None
        self._given_prev_close: Optional[Tuple[str, float]] = None
        self.stance: Optional[MarketStance] = None
        self.market_stance: Optional[MarketStance] = None
        self.self_stance = False  # 기준 종목 자신: 적용 값 = 그 틱에 계산한 자기 등급
        self._exit_retry_until = 0.0  # 매도 실패 후 재시도 가능 시각 (매 틱 재주문·알림 폭주 방지)
        self._add_retry_until = 0.0  # 추가매수 실패·거절 후 다시 볼 수 있는 시각
        self._pnl_today = 0.0  # 오늘 실현손익 (confirm_sell 에서 누적, 날짜가 바뀌면 0)
        self.position: Optional[Position] = None
        self.pending: Optional[str] = None  # "BUY"/"SELL" 주문 결과 대기
        self.trades: List[Trade] = []
        self._day: Optional[str] = None
        self.trades_today = 0
        self._cooldown_until = 0.0
        self._cooldown_reason = "청산 후 대기"
        self._pause_until = 0.0
        self._consec_losses = 0
        self.last_block: str = ""  # 진입하지 않은 이유 (대시보드 표시용)

    # ------------------------------------------------------------------ 상태

    @property
    def indicators(self) -> Dict[str, Optional[float]]:
        """현재 EMA 값들 (대시보드 표시용).

        Returns:
            {"ema_fast", "ema_slow", "ema_trend"} - 아직 틱이 없으면 None.
        """
        return {"ema_fast": self._ema_fast, "ema_slow": self._ema_slow, "ema_trend": self._ema_trend}

    def tick_size(self, price: float) -> float:
        """호가 단위: 관측한 최소 스프레드(ETF 외 종목 대응), 없으면 ETF 규칙

        최근 300틱 스프레드만 봐서 이상 호가 하나가 세션 내내 남지 않는다.

        Args:
            price: 관측 스프레드가 없을 때 ETF 규칙에 넣을 가격.

        Returns:
            호가 단위(원).
        """
        return min(self._spreads) if self._spreads else etf_tick_size(price)

    def exit_targets(self, entry: float) -> ExitTargets:
        """진입가 기준 청산 폭. 설정 %(변동성 폭이 켜져 있고 준비됐으면 고저폭 × 배수)와 호가 칸 하한 중 큰 값

        변동성 폭은 각 % 설정의 VOL_BAND 배 범위로 자르고, 트레일 발동선도 트레일 폭과 같은 비율로 바꾼다.
        익절 ≥ min_tp_ticks 칸, 손절 ≥ min_sl_ticks 칸, 트레일 폭 ≥ 1칸, 발동선 ≥ 폭 + 2칸
        (발동선 = 폭이면 본전 청산 후 매도 1칸 손해로 손실). 보유시간은 (익절 배율)² 배, 최대 4배.

        Args:
            entry: 진입가(평균단가).

        Returns:
            `ExitTargets` (진입 시 `Position.targets` 에 고정한다).
        """
        p = self.params
        tick_pct = self.tick_size(entry) / entry * 100
        base_tp, base_sl, base_trail, base_act = p.take_profit_pct, p.stop_loss_pct, p.trailing_pct, p.trail_activate_pct
        vol = self.recent_vol_pct()
        if vol is not None:
            lo, hi = VOL_BAND

            def band(x: float, ref: float) -> float:
                """x 를 설정 % ref 의 VOL_BAND 배 범위로 자른다."""
                return min(max(x, ref * lo), ref * hi)

            base_tp = band(vol * p.vol_tp_mult, p.take_profit_pct)
            base_sl = band(vol * p.vol_sl_mult, p.stop_loss_pct)
            if p.trailing_pct > 0:
                scaled = band(vol * p.vol_trail_mult, p.trailing_pct)
                base_act, base_trail = p.trail_activate_pct * scaled / p.trailing_pct, scaled  # 발동선도 같은 비율로
        tp = max(base_tp, p.min_tp_ticks * tick_pct)
        sl = max(base_sl, p.min_sl_ticks * tick_pct)
        trail = max(base_trail, tick_pct) if p.trailing_pct > 0 else 0.0
        # 트레일링 발동선은 폭 + 2칸 이상: 발동선 = 폭이면 본전에서 청산되고 매도 체결 1칸 손해로 손실이 된다
        activate = max(base_act, trail + 2 * tick_pct)
        # 호가 칸 하한으로 넓어진 만큼만 보유시간을 늘린다 (변동성 폭은 폭과 흔들림이 같이 커져 늘릴 필요 없음)
        hold = p.max_hold_sec * min(4.0, (tp / base_tp) ** 2)
        return ExitTargets(tp, sl, trail, activate, round(hold), tick_pct, None if vol is None else round(vol, 4),
                           trend_hold_sec=round(hold) * p.trend_hold_mult)

    def recent_vol_pct(self) -> Optional[float]:
        """최근 vol_window_min 분의 평균 1분 고저폭(%). 꺼져 있거나 봉이 모자라면 None.

        진행 중인 분은 빼고, 틱이 VOL_MIN_BAR_TICKS 보다 적은 봉도 뺀다. 창의 절반 이상(올림) 봉이 있어야 한다
        - 봇을 켠 직후나 조회가 오래 끊긴 뒤에는 고정 % 로 돌아간다.

        Returns:
            (고가-저가)/중간값 × 100 의 평균, 또는 None.
        """
        n = self.params.vol_window_min
        if n <= 0 or not self._bars:
            return None
        cur = self._bars[-1][0]
        ranges = [(hi - lo) / ((hi + lo) / 2) * 100 for m, hi, lo, cnt in self._bars
                  if cur - n <= m < cur and cnt >= VOL_MIN_BAR_TICKS]
        if len(ranges) < (n + 1) // 2:
            return None
        return sum(ranges) / len(ranges)

    def _update_bar(self, ts: float, price: float) -> None:
        """실시간 틱을 1분 봉(고가·저가·틱 수)에 반영한다."""
        minute = int(ts // 60)
        bar = self._bars[-1] if self._bars else None
        if bar is not None and bar[0] == minute:
            bar[1], bar[2], bar[3] = max(bar[1], price), min(bar[2], price), bar[3] + 1
        elif bar is None or minute > bar[0]:  # 시계가 뒤로 가면(재생 파일 섞임 등) 무시
            self._bars.append([minute, price, price, 1])

    def unrealized_pct(self, price: float) -> Optional[float]:
        """포지션의 평가 수익률(%, 비용 제외).

        Args:
            price: 평가 가격.

        Returns:
            (price / 평균단가 - 1) × 100. 포지션이 없으면 None.
        """
        if not self.position:
            return None
        return (price / self.position.entry - 1) * 100

    def minute_prices(self) -> Tuple[List[Tuple[float, float]], Optional[str]]:
        """오늘 분별 마지막 가격 기록과 그 날짜 (장중에 새로 만든 엔진의 `seed` 용).

        Returns:
            ([(그 분의 시작 epoch 초, 가격), ...], "YYYYMMDD" 또는 틱을 받기 전이면 None).
        """
        return [(m * 60.0, px) for m, px in self._minute_px], self._day

    def realized_pnl_today(self) -> float:
        """오늘 실현손익 누적(원, 비용 차감 추정치). 날짜가 바뀌면 첫 틱에서 0 으로 돌아간다.

        Returns:
            오늘 `confirm_sell` 로 확정된 손익 합.
        """
        return self._pnl_today

    # ------------------------------------------------------------------ 틱 처리

    def _update(self, ts: float, price: float) -> None:
        """틱 1개로 EMA·추세 기록·틱 창을 갱신한다. 날짜가 바뀌면 일일 카운터·지표를 초기화한다."""
        day = _day_of(ts)
        if day != self._day:  # 날짜가 바뀌면 일일 카운터/지표 초기화
            self._day = day
            self.trades_today = 0
            self._pnl_today = 0.0
            self._consec_losses = 0
            self._pause_until = 0.0
            self._ticks.clear()
            self._ticks_cut = None
            self._trend_hist.clear()
            self._bars.clear()
            self._minute_px.clear()
            # 장중 시작 때 미리 받은 그날 시가는 첫 틱·seed(날짜 초기화)에서 지우지 않는다
            given = self._given_open
            self._day_open = given[1] if given is not None and given[0] == day else None
            self._down_day = self._down_hour = False
            self.regime = None
            given_pc = self._given_prev_close  # 전일 종가도 시가처럼 그날 것만 남긴다
            self._prev_close = given_pc[1] if given_pc is not None and given_pc[0] == day else None
            self.stance = None
            self._ema_fast = self._ema_slow = self._ema_trend = None
            self._first_ts = ts
            self._last_ts = None
        if self._first_ts is None:
            self._first_ts = ts
        if self._last_ts is None or self._ema_fast is None:
            self._ema_fast = self._ema_slow = self._ema_trend = price
        else:
            dt = max(0.0, ts - self._last_ts)
            self._ema_fast += (1 - math.exp(-dt / self.params.fast_sec)) * (price - self._ema_fast)
            self._ema_slow += (1 - math.exp(-dt / self.params.slow_sec)) * (price - self._ema_slow)
            # 추세 EMA 는 필터를 꺼도 계속 갱신한다 (운영 중 켰을 때 멈춰 있던 값으로 판단하지 않게)
            self._ema_trend += (1 - math.exp(-dt / self._trend_tau)) * (price - self._ema_trend)
        self._last_ts = ts
        if self._ema_trend is not None:
            self._trend_hist.append((ts, self._ema_trend))
            span = self._trend_tau / 3
            while len(self._trend_hist) > 1 and ts - self._trend_hist[1][0] >= span:
                self._trend_hist.popleft()
        minute = int(ts // 60)
        if self._minute_px and self._minute_px[-1][0] == minute:
            self._minute_px[-1] = (minute, price)
        elif not self._minute_px or minute > self._minute_px[-1][0]:
            self._minute_px.append((minute, price))
        if self._day_open is None and _hhmm(ts) >= "09:00":  # 시가를 못 받았으면 오늘 첫 정규장 가격
            self._day_open = price
        self._update_regime(price)
        if self._prev_close and _hhmm(ts) >= "09:00":  # 켜짐과 무관하게 계산 (운영 중 켜기·섀도 켬/끔 비교·재생 등급 표)
            self.stance = classify(price, self._prev_close, self.stance)
        if self.self_stance:  # 기준 종목 자신은 이 틱의 등급 그대로 (등급이 바뀐 그 틱에 앞 등급으로 정하지 않게)
            self.market_stance = self.stance
        p = self.params
        horizon = max(p.breakout_sec, p.window_sec if p.mode == "reversion" else 0.0) + 5  # momentum 은 window_sec 안 씀
        self._ticks.append((ts, price))
        while self._ticks and ts - self._ticks[0][0] > horizon:
            self._ticks_cut = self._ticks.popleft()[0]

    def set_day_open(self, price: float, day: Optional[str] = None) -> None:
        """그날 시가를 알려 준다 (봇을 장중에 켰을 때 일간 하락 판단용). 0 이하·None 은 무시한다.

        첫 틱·seed 전에 불러도 그 날짜의 첫 틱(날짜 초기화)에서 지워지지 않는다.

        Args:
            price: 시가 (KIS 일봉의 오늘 행).
            day: 시가의 날짜 "YYYYMMDD". 없으면 엔진이 보고 있는 날짜, 그것도 없으면 오늘.
        """
        if not price or price <= 0:
            return
        day = day or self._day or datetime.now().strftime("%Y%m%d")
        self._given_open = (day, float(price))
        if self._day in (None, day):  # 틱 전이면 바로 보이게 두고, 첫 틱의 날짜 초기화가 _given_open 으로 다시 넣는다
            self._day_open = float(price)

    @property
    def prev_close(self) -> Optional[float]:
        """지금 날짜에 쓰는 전일 종가 (`set_prev_close` 로 받은 값, 없으면 None)."""
        return self._prev_close

    def set_prev_close(self, price: float, day: Optional[str] = None) -> None:
        """그날의 전일 종가를 알려 준다 (시장 스탠스 = 전일 종가 대비 등락 등급). 0 이하·None 은 무시한다.

        `set_day_open` 과 같은 규칙: 첫 틱·seed 전에 불러도 그 날짜의 첫 틱(날짜 초기화)에서 지워지지 않고,
        다른 날짜의 값은 쓰지 않는다.

        Args:
            price: 전일 종가 (KIS 일봉의 오늘 앞 행 종가).
            day: 이 값을 쓸 날짜 "YYYYMMDD" (전일이 아니라 오늘). 없으면 엔진이 보고 있는 날짜, 그것도 없으면 오늘.
        """
        if not price or price <= 0:
            return
        day = day or self._day or datetime.now().strftime("%Y%m%d")
        self._given_prev_close = (day, float(price))
        if self._day in (None, day):  # 틱 전이면 바로 보이게 두고, 첫 틱의 날짜 초기화가 다시 넣는다
            self._prev_close = float(price)

    def _update_regime(self, price: float) -> None:
        """스테이지 1: 종목 자체의 일간·시간 하락 국면을 갱신해 `regime` 에 사유를 둔다 (히스테리시스 포함)."""
        p = self.params
        reasons = []
        if p.regime_day_pct > 0 and self._day_open:
            chg = (price / self._day_open - 1) * 100
            limit = p.regime_day_pct * (REGIME_RELEASE if self._down_day else 1.0)
            self._down_day = chg <= -limit
            if self._down_day:
                reasons.append(f"일간 하락 (시가 대비 {chg:+.2f}%)")
        else:
            self._down_day = False
        past = self._price_minutes_ago(REGIME_LOOKBACK_MIN)
        if p.regime_hour_pct > 0 and past:
            chg = (price / past - 1) * 100
            limit = p.regime_hour_pct * (REGIME_RELEASE if self._down_hour else 1.0)
            self._down_hour = chg <= -limit
            if self._down_hour:
                reasons.append(f"시간 하락 (60분 {chg:+.2f}%)")
        else:
            self._down_hour = False
        self.regime = " · ".join(reasons) or None

    def down_regime(self) -> Optional[str]:
        """스테이지 1 결과: 종목 자체 또는 시장 기준 종목이 하락 국면이면 사유, 아니면 None.

        Returns:
            "일간 하락 (…)"/"시간 하락 (…)"/"시장 …" 을 합친 문구 또는 None.
        """
        parts = [x for x in (self.regime, f"시장 {self.market_regime}" if self.market_regime else None) if x]
        return " · ".join(parts) or None

    def _price_minutes_ago(self, minutes: int) -> Optional[float]:
        """minutes 분 전(그 분 또는 그 이전 가장 가까운 분)의 마지막 가격. 기록이 그만큼 없으면 None.

        `_update` 가 먼저 현재 분을 넣으므로 기록은 비어 있지 않다.
        """
        target = self._minute_px[-1][0] - minutes
        if self._minute_px[0][0] > target:
            return None
        found = self._minute_px[0][1]
        for m, px in self._minute_px:  # 오름차순 - target 이하 중 마지막
            if m <= target:
                found = px
        return found

    @property
    def _trend_tau(self) -> float:
        """추세 EMA 시정수(초). 필터가 꺼져 있어도(trend_sec<=0) 900초로 계속 갱신한다."""
        return self.params.trend_sec if self.params.trend_sec > 0 else 900.0

    def seed(self, points: List[Tuple[float, float]], day: Optional[str] = None) -> int:
        """
        과거 가격(예: 오늘 1분봉 종가)으로 지표만 미리 채운다 (매매 판단 없음).
        봇을 켤 때마다 추세 필터가 몇 분씩 준비 상태로 멈추지 않게 하려는 것.
        그날(기본 오늘) 점만 쓰고, 실시간 틱을 받기 시작했으면 쓰지 않는다. 채운 개수를 돌려준다.

        Args:
            points: [(epoch 초, 가격), ...]. 순서 무관(정렬해서 쓴다), 가격 0·None 은 버린다.
            day: 쓸 날짜 "YYYYMMDD" (재생 백테스트가 과거 날짜를 채울 때). 없으면 오늘.

        Returns:
            반영한 점 개수. 이미 실시간 틱을 받았으면 0.
        """
        if self._last_ts is not None:
            return 0  # 이미 실시간 틱을 받기 시작했으면 섞지 않는다
        today = day or datetime.now().strftime("%Y%m%d")
        pts = sorted((ts, float(px)) for ts, px in points
                     if px and px > 0 and _day_of(ts) == today)
        for ts, px in pts:
            self._update(ts, px)
            self._prev_price = px
        return len(pts)

    def on_tick(
        self,
        ts: float,
        price: float,
        bid_volume: Optional[float] = None,
        ask_volume: Optional[float] = None,
        best_bid: Optional[float] = None,
        best_ask: Optional[float] = None,
    ) -> Optional[ScalpDecision]:
        """틱 1개 처리. 주문이 필요하면 결정을 돌려준다 (결과 확인 전까지 추가 결정 없음).

        결정을 돌려줄 때 `pending` 을 세운다(신규 "BUY", 추가매수 "ADD", 청산 "SELL"). 주문은 하지 않는다.
        보유 중에는 청산을 먼저 보고, 청산 사유가 없을 때만 추가매수를 본다. 매도 실패 후에는
        `order_failed` 가 정한 시각까지 청산 판단을 쉰다.

        Args:
            ts: 틱 시각(epoch 초).
            price: 현재가. None·0 이하면 무시한다.
            bid_volume: 총 매수잔량 (잔량비 조건, 없으면 조건 생략).
            ask_volume: 총 매도잔량.
            best_bid: 매수1 호가 (스프레드·호가 단위 추정).
            best_ask: 매도1 호가.

        Returns:
            주문 결정, 없으면 None (진입 안 한 이유는 `last_block`).
        """
        if price is None or price <= 0:
            return None
        prev = self._prev_price
        self._update(ts, price)
        self._update_bar(ts, price)
        self._prev_price = price
        if best_bid and best_ask and best_ask > best_bid:
            self._spreads.append(best_ask - best_bid)
        if self.pending:
            return None
        if self.position:
            pos = self.position
            pos.peak = max(pos.peak, price)
            pos.low = price if pos.low is None else min(pos.low, price)
            if ts < self._exit_retry_until:
                return None
            reason = self._exit_reason(ts, price)
            if reason:
                self.pending = "SELL"
                return ScalpDecision("SELL", self.position.qty, price, reason)
            add = self._add_decision(ts, price, prev, bid_volume, ask_volume, best_bid, best_ask)
            if add:
                self.pending = "ADD"
            return add
        reason = self._entry_reason(ts, price, prev, bid_volume, ask_volume, best_bid, best_ask)
        if reason:
            s = self.market_stance  # 시장 스탠스 배율은 신규 진입 금액에만 (추가매수는 직전 수량 × add_ratio 라 이중 적용)
            mult = s.mult if self.params.stance and s is not None else 1.0
            # 1e-6: 금액 × 배율의 부동소수점 꼬리로 경계에서 1주를 잃지 않게. 줄여도 최소 1주(막는 것은 급락 관문뿐)
            qty = max(1, int((self.params.order_amount * mult + 1e-6) // price))
            base = max(1, int((self.params.order_amount + 1e-6) // price))
            if qty > base:  # 배율로 늘린 몫만 종목 보유 금액 상한 안으로 (원래 수량 아래로는 줄이지 않는다)
                qty = max(base, min(qty, int(self.position_limit_amount() // price)))
            self.pending = "BUY"
            return ScalpDecision("BUY", qty, price, reason)
        return None

    def _spread_too_wide(self, price: float, bid: Optional[float], ask: Optional[float]) -> bool:
        """매도1-매수1 스프레드가 max_spread_pct(%) 를 넘는지 (호가가 없으면 False)."""
        return bool(bid and ask and ask > bid and (ask - bid) / price * 100 > self.params.max_spread_pct)

    def _window(self, ts: float, sec: float) -> List[float]:
        """직전 sec 초 가격 (현재 틱 제외). 그 구간 일부를 이미 버렸으면 빈 목록 ("틱 부족"으로 판단 보류).

        보관 기간은 현재 설정의 창 길이로 정해지므로, 운영 중 더 긴 창으로 바꾸면 기록이 다시 찰 때까지
        잘린 창의 고가·평균으로 진입하지 않게 한다.
        """
        if self._ticks_cut is not None and self._ticks_cut >= ts - sec:
            return []
        return [px for t, px in self._ticks if ts - sec <= t < ts]

    def _momentum_block(self, ts: float, price: float, bid_v: Optional[float],
                        ask_v: Optional[float], entry: bool = True) -> Tuple[Optional[str], float]:
        """돌파·EMA 정배열·잔량비 확인. (막힌 이유 또는 None, 직전 고가)

        entry=True(신규 진입)일 때만 돌파 폭·박스 폭 하한을 본다 - 추가매수는 이미 오르는 중이라
        한 칸씩 오르는 추세에서 피라미딩이 막히면 안 된다 (max_chase_pct 를 추가매수에 안 쓰는 것과 같은 이유).
        """
        p = self.params
        window = self._window(ts, p.breakout_sec)
        if len(window) < 3:
            return "틱 부족", 0.0
        hi = max(window)
        if price <= hi:
            return "돌파 대기", hi
        tick = self.tick_size(price)
        if entry and p.breakout_min_ticks > 1 and price < hi + p.breakout_min_ticks * tick - 1e-9:
            return f"돌파 폭 부족 ({(price - hi) / tick:.0f}칸 < {p.breakout_min_ticks}칸)", hi
        if entry and p.min_range_ticks > 0 and hi - min(window) < p.min_range_ticks * tick - 1e-9:
            return f"돌파 구간 폭 부족 ({(hi - min(window)) / tick:.0f}칸 < {p.min_range_ticks}칸)", hi
        if not (self._ema_fast and self._ema_slow and self._ema_fast > self._ema_slow):
            return "추세 약함 (빠른 EMA ≤ 느린 EMA)", hi
        if p.min_imbalance and bid_v and ask_v and bid_v / ask_v < p.min_imbalance:
            return f"매수잔량 부족 ({bid_v / ask_v:.2f})", hi
        return None, hi

    def _entry_reason(self, ts: float, price: float, prev: Optional[float], bid_v: Optional[float],
                      ask_v: Optional[float], bid: Optional[float], ask: Optional[float]) -> Optional[str]:
        """신규 진입 사유. 진입하지 않으면 None 을 돌려주고 이유를 `last_block` 에 남긴다.

        준비 시간·시각·일일 한도·쿨다운·연속 손실 중지·스프레드·추세 필터를 먼저 보고,
        그다음 mode 별 신호(momentum 돌파 / reversion z-score 반등)를 본다.
        """
        p = self.params

        def block(why: str) -> None:
            """진입하지 않은 이유를 기록 (호출부는 `return block(...)` 으로 None 을 돌려준다)."""
            self.last_block = why

        if self._first_ts is None or ts - self._first_ts < p.slow_sec:
            left = p.slow_sec - (ts - (self._first_ts or ts))
            return block(f"지표 준비 중 ({_fmt_left(left)} 남음)")
        if _hhmm(ts) >= p.no_entry_after:
            return block(f"{p.no_entry_after} 이후 신규 진입 금지")
        gate = self._entry_gate(ts, price)
        if gate:
            return block(gate)
        if self.trades_today >= p.max_trades_per_day:
            return block(f"하루 거래 한도 {p.max_trades_per_day}회")
        if ts < self._cooldown_until:
            return block(self._cooldown_reason)
        if p.max_consecutive_losses <= 0:  # 0 으로 끄면 걸려 있던 중지를 지운다 (나중에 다시 켜도 되살아나지 않게)
            self._pause_until = 0.0
        if ts < self._pause_until:
            return block(f"연속 {p.max_consecutive_losses}회 손실로 일시 중지")
        if self._spread_too_wide(price, bid, ask):
            return block("스프레드 과대")
        if p.trend_sec > 0:
            need = min(p.trend_sec, 1800) / 3
            if ts - self._first_ts < need:
                return block(f"추세 필터 준비 중 ({_fmt_left(need - (ts - self._first_ts))} 남음)")
            if p.mode == "momentum":
                # 돌파 매수는 가격이 추세선 위에 있을 때만
                if self._ema_trend is not None and price < self._ema_trend:
                    return block(f"하락 추세 (가격 < {p.trend_sec:.0f}초 EMA {self._ema_trend:,.0f})")
            else:
                # 되돌림 매수는 가격이 평균 아래로 빠진 순간을 사므로, 추세선 자체가 내려가는지로 판단
                slope = self._trend_slope(ts)
                if slope is not None and slope < 0:
                    return block("하락 추세 (추세 EMA 하락 중)")

        if p.mode == "momentum":
            why, hi = self._momentum_block(ts, price, bid_v, ask_v)
            if why:
                return block(why)
            if p.max_chase_pct > 0 and self._ema_trend:
                # 추세선에서 멀리 올라간 돌파는 되돌림이 잦다 (분봉 20일: 0.1% 상한이면 거래 -70%, 거래당 손실 감소)
                gap = (price / self._ema_trend - 1) * 100
                if gap > p.max_chase_pct:
                    return block(f"추격 매수 제한 (추세선 +{gap:.2f}% > {p.max_chase_pct:.2f}%)")
            return f"모멘텀 돌파 {price:,.0f} > {p.breakout_sec:.0f}초 고가 {hi:,.0f}"

        window = self._window(ts, p.window_sec)
        if len(window) < 10:
            return block("틱 부족")
        mean = sum(window) / len(window)
        sd = (sum((x - mean) ** 2 for x in window) / len(window)) ** 0.5
        if sd <= 0:
            return block("변동 없음")
        z = (price - mean) / sd
        if z > -p.reversion_z:
            return block(f"되돌림 대기 (z={z:.1f})")
        if prev is None or price <= prev:
            return block("반등 확인 대기")
        return f"되돌림 z={z:.1f} 반등 (평균 {mean:,.0f})"

    def _entry_gate(self, ts: float, price: float) -> Optional[str]:
        """스테이지 1 하락 국면·시장 스탠스 급락·호가 1칸 비용 확인 (신규 진입·추가매수 공통). 막히면 사유, 아니면 None."""
        p = self.params
        down = self.down_regime()
        if down:
            return f"하락 국면 - {down}"
        s = self.market_stance
        if p.stance and s is not None and s.blocks:
            return f"시장 스탠스 {s.describe()}"
        if p.max_tick_pct > 0:
            tick_pct = self.tick_size(price) / price * 100
            if tick_pct > p.max_tick_pct:
                return f"호가 1칸 {tick_pct:.2f}% > {p.max_tick_pct:.2f}% (비용 과다)"
        return None

    def _trend_slope(self, ts: float) -> Optional[float]:
        """추세 EMA 의 최근 trend_sec/3 초 변화량 (데이터 부족 시 None)"""
        if len(self._trend_hist) < 2 or ts - self._trend_hist[0][0] < self.params.trend_sec / 6:
            return None
        return self._trend_hist[-1][1] - self._trend_hist[0][1]

    def in_uptrend(self, ts: float, price: float) -> bool:
        """가격이 추세선 위이고 추세선이 내려가지 않음 (추세 필터가 꺼져 있으면 False)

        trend_hold 설정과 독립이다(추가매수 조건이 이것만 본다).

        Args:
            ts: 틱 시각(epoch 초).
            price: 현재가.

        Returns:
            상승 추세면 True. 기울기 데이터가 부족하면 가격 조건만 본다.
        """
        if self.params.trend_sec <= 0 or not self._ema_trend or price <= self._ema_trend:
            return False
        slope = self._trend_slope(ts)
        return slope is None or slope >= 0

    def riding_trend(self, ts: float, price: float) -> bool:
        """추세 보유 중인지: trend_hold 켜짐 + momentum + 트레일링 있음 + 수익 상태 + 상승 추세

        True 면 고정 익절·보유시간 청산을 건너뛰고 트레일링으로만 판다(보유시간 × trend_hold_mult 까지).

        Args:
            ts: 틱 시각(epoch 초).
            price: 현재가.

        Returns:
            추세 보유 조건을 모두 만족하면 True (포지션이 없으면 False).
        """
        p, pos = self.params, self.position
        if not (p.trend_hold and pos and p.mode == "momentum" and price > pos.entry):
            return False
        tg = pos.targets or self.exit_targets(pos.entry)
        return tg.trail_pct > 0 and self.in_uptrend(ts, price)

    def position_limit_amount(self) -> float:
        """종목 보유 금액 상한(원): max_position_amount, 0 이면 1회 매수 금액의 2배.

        Returns:
            추가매수 여유 계산에 쓰는 상한 금액.
        """
        p = self.params
        return p.max_position_amount or 2 * p.order_amount

    def _add_decision(self, ts: float, price: float, prev: Optional[float], bid_v: Optional[float],
                      ask_v: Optional[float], bid: Optional[float], ask: Optional[float]) -> Optional[ScalpDecision]:
        """추가매수: 수익 중 + 새 고가 돌파 + 추세 유지 + 한도 이내면 결정 (조건이 안 맞으면 None, 표시 문구 없음)"""
        p, pos = self.params, self.position
        assert pos is not None
        if p.max_adds <= 0 or pos.adds >= p.max_adds or p.mode != "momentum":
            return None
        if ts < self._add_retry_until or ts - max(pos.entry_ts, pos.last_add_ts) < p.cooldown_sec:
            return None
        if _hhmm(ts) >= p.no_entry_after or self._entry_gate(ts, price):
            return None
        tick_pct = self.tick_size(price) / price * 100
        gain = (price / pos.entry - 1) * 100
        if gain < max(p.add_trigger_pct, ADD_MIN_TICKS * tick_pct) - 1e-9:
            return None
        if self._spread_too_wide(price, bid, ask) or self._momentum_block(ts, price, bid_v, ask_v, entry=False)[0]:
            return None
        if p.trend_sec > 0 and not self.in_uptrend(ts, price):  # 추세 보유 설정과 무관하게 추세는 확인
            return None
        room = self.position_limit_amount() - pos.qty * price
        qty = min(max(1, int((pos.last_lot or pos.qty) * p.add_ratio)), int(room // price))
        if qty < 1:
            return None
        return ScalpDecision("BUY", qty, price,
                             f"추가매수 {pos.adds + 1}/{p.max_adds} 수익 {gain:+.2f}% · {p.breakout_sec:.0f}초 고가 돌파")

    def _exit_reason(self, ts: float, price: float) -> Optional[str]:
        """청산 사유 (장 마감·익절·손절·본전·트레일링·평균 회복·보유시간 순, 먼저 걸리는 것). 없으면 None."""
        p, pos = self.params, self.position
        assert pos is not None
        tg = pos.targets or self.exit_targets(pos.entry)
        chg = (price / pos.entry - 1) * 100
        if _hhmm(ts) >= p.flatten_at:
            return f"장 마감 정리 ({chg:+.2f}%)"
        if p.regime_exit and chg < 0:
            down = self.down_regime()  # 보유 중 하락 국면으로 바뀌면 손실 포지션을 더 끌지 않는다 (수익 중이면 기존 규칙대로)
            if down:
                return f"하락 국면 청산 {chg:+.2f}% ({down})"
        eps = 1e-9  # 정확히 N칸 움직임이 부동소수 오차로 빠지지 않게
        riding = self.riding_trend(ts, price)
        if chg >= tg.tp_pct - eps and not riding:
            return f"익절 {chg:+.2f}%"
        if chg <= -tg.sl_pct + eps:
            return f"손절 {chg:+.2f}%"
        if pos.stop_floor is not None and price <= pos.stop_floor + eps:
            return f"본전 청산(추가매수 후) {chg:+.2f}%"
        peak_chg = (pos.peak / pos.entry - 1) * 100
        if tg.trail_pct > 0 and peak_chg >= tg.trail_activate_pct - eps and price <= pos.peak * (1 - tg.trail_pct / 100):
            return f"트레일링 {chg:+.2f}% (고점 {peak_chg:+.2f}%)"
        if p.mode == "reversion":
            window = self._window(ts, p.window_sec)
            if window and chg > 0 and price >= sum(window) / len(window):
                return f"평균 회복 {chg:+.2f}%"
        held = ts - pos.entry_ts
        trend_hold = tg.trend_hold_sec if tg.trend_hold_sec is not None else tg.max_hold_sec * p.trend_hold_mult
        if held >= tg.max_hold_sec and not (riding and held < trend_hold):
            return f"보유시간 초과 {chg:+.2f}%"
        return None

    # ------------------------------------------------------------------ 주문 결과

    def confirm_buy(self, qty: int, price: float, ts: float) -> None:
        """매수 체결. 보유 중이면 추가매수로 보고 합친다 (평균단가·폭 재계산, 손절선을 본전으로)

        `pending` 을 푼다. 신규 진입만 `trades_today` 에 센다(추가매수는 제외).

        Args:
            qty: 체결 수량.
            price: 체결(추정) 가격.
            ts: 체결 확인 시각(epoch 초).
        """
        pos = self.position
        if pos is not None:
            total = pos.qty + qty
            pos.entry = (pos.entry * pos.qty + price * qty) / total
            pos.qty, pos.last_lot, pos.last_add_ts = total, qty, ts
            pos.adds += 1
            pos.peak = max(pos.peak, price)
            pos.low = price if pos.low is None else min(pos.low, price)
            pos.targets = self.exit_targets(pos.entry)
            p = self.params
            breakeven = pos.entry * (1 + (2 * p.commission_pct + p.sell_tax_pct) / 100)
            pos.stop_floor = min(breakeven, price - 2 * self.tick_size(price))  # 너무 붙어 바로 걸리지 않게
            self.pending = None
            return
        # 포지션을 먼저 세우고 pending 을 푼다 - 짝 종목 스레드가 그 사이에 '둘 다 없음'으로 보지 않게
        self.position = Position(qty=qty, entry=price, entry_ts=ts, peak=price, targets=self.exit_targets(price),
                                 last_lot=qty, low=price)
        self.pending = None
        self.trades_today += 1

    def confirm_sell(self, price: float, ts: float, reason: str = "") -> Trade:
        """매도(전량 청산) 체결. 거래를 기록하고 포지션·`pending` 을 비운 뒤 쿨다운을 건다.

        비용 차감 손익이 음수면 연속 손실을 세고, max_consecutive_losses 회면
        pause_after_losses_sec 동안 진입을 멈춘다.

        Args:
            price: 체결(추정) 가격.
            ts: 체결 확인 시각(epoch 초).
            reason: 청산 사유 (Trade 기록용).

        Returns:
            기록한 `Trade`.

        Raises:
            AssertionError: 포지션이 없을 때.
        """
        assert self.position is not None
        p = self.params
        trade = self._record_trade(self.position.qty, price, ts, reason)
        net = trade.net_pct
        self.position = None
        self.pending = None
        self._cooldown_until = ts + p.cooldown_sec
        self._cooldown_reason = "청산 후 대기"
        if net < 0 and p.max_consecutive_losses > 0:  # 꺼져 있을 때는 세지 않는다 (다시 켜자마자 멈추지 않게)
            self._consec_losses += 1
            if self._consec_losses >= p.max_consecutive_losses:
                self._pause_until = ts + p.pause_after_losses_sec
                self._consec_losses = 0
        else:
            self._consec_losses = 0
        return trade

    def _record_trade(self, qty: int, price: float, ts: float, reason: str) -> Trade:
        """보유 포지션 중 qty 주를 price 에 청산한 거래를 기록하고 오늘 손익에 더한다 (포지션 정리는 호출부).

        Args:
            qty: 청산 수량.
            price: 체결(추정) 가격.
            ts: 청산 시각(epoch 초) - 오늘 날짜면 `realized_pnl_today` 에 더한다.
            reason: 청산 사유.

        Returns:
            기록한 `Trade` (비용 차감 손익 추정치).
        """
        p, pos = self.params, self.position
        assert pos is not None
        gross = (price / pos.entry - 1) * 100
        cost = p.commission_pct * 2 + p.sell_tax_pct
        net = gross - cost
        pnl = qty * (price - pos.entry) - qty * (pos.entry * p.commission_pct + price * (p.commission_pct + p.sell_tax_pct)) / 100
        hi, lo = max(pos.peak, price), min(pos.entry if pos.low is None else pos.low, price)
        trade = Trade(pos.entry_ts, ts, qty, pos.entry, price, reason, round(gross, 4), round(net, 4), round(pnl, 1),
                      mfe_pct=round((hi / pos.entry - 1) * 100, 4), mae_pct=round((lo / pos.entry - 1) * 100, 4))
        self.trades.append(trade)
        if _day_of(ts) == self._day:
            self._pnl_today += trade.pnl
        return trade

    def restore_position(self, pos: Position) -> None:
        """저장해 둔 봇 포지션을 되돌린다 (재시작 뒤 세션 시작 대조 - 원래 진입가·시각·청산 폭 그대로).

        진입 횟수(trades_today)에는 세지 않는다. 결과 대기(`pending`)와 매도 재시도 간격은 비운다.

        Args:
            pos: 되돌릴 포지션 (`position_from_dict`).
        """
        self.position = pos
        self.pending = None
        self._exit_retry_until = 0.0

    def order_failed(self, ts: float, retry_after_sec: float = 5.0, reason: str = "주문 실패 후 대기") -> None:
        """주문 실패·주문 전 거절: 대기 상태를 풀고 retry_after_sec 뒤 다시 판단 (reason 은 대기 중 표시 문구).
        보유 중(매도 실패)이면 청산 재시도도 retry_after_sec 뒤로 미룬다.

        추가매수("ADD") 실패면 포지션은 그대로 두고 추가매수만 쉰다. 호출부는 결정 뒤 주문 처리 중
        예외가 나도 이것을 불러 `pending` 을 풀어야 한다.

        Args:
            ts: 실패 확인 시각(epoch 초).
            retry_after_sec: 다시 판단할 때까지 기다릴 초.
            reason: 대기 중 표시 문구 (`last_block`).
        """
        if self.pending == "ADD":  # 추가매수 실패: 포지션은 그대로, 추가만 잠시 쉰다
            self.pending = None
            self._add_retry_until = ts + retry_after_sec
            self.last_block = reason
            return
        if self.pending == "SELL" or (self.position and not self.pending):
            self._exit_retry_until = ts + retry_after_sec
        self.pending = None
        if ts + retry_after_sec >= self._cooldown_until:
            self._cooldown_until = ts + retry_after_sec
            self._cooldown_reason = reason
        self.last_block = reason

    def reconcile(self, broker_qty: int, price: Optional[float] = None, ts: Optional[float] = None) -> bool:
        """증권사 보유 수량이 엔진 추적 수량보다 적으면 맞춘다 (기존 보유분은 건드리지 않도록 하향만).
        조회 실패를 0 으로 넘기지 말 것 - 호출부가 성공한 조회만 넘긴다. 바뀌었으면 True

        주문 결과 대기(`pending`) 중에는 맞추지 않는다. 늘리지는 않는다(테스트로 사둔 기존 보유분 보호).
        price·ts 를 주면 줄어든 수량을 그 가격에 청산한 거래로 기록한다(추정 손익) - 계좌에서 사라진 주식의 손익이
        하루 손실 한도·대시보드 손익에서 빠지지 않게.

        Args:
            broker_qty: 성공한 잔고 조회의 해당 종목 보유수량 (0 이하면 포지션 삭제).
            price: 줄어든 수량을 청산한 것으로 볼 가격 (None 이면 기록 없이 수량만 맞춤).
            ts: 그 시각(epoch 초).

        Returns:
            포지션을 줄였거나 지웠으면 True.
        """
        if self.position and not self.pending and broker_qty < self.position.qty:
            removed = self.position.qty - max(broker_qty, 0)
            if price is not None and ts is not None and price > 0:
                self._record_trade(removed, price, ts, f"잔고 대조 (계좌에서 {removed}주 줄어 현재가로 추정)")
            if broker_qty <= 0:
                self.position = None
            else:
                self.position.qty = broker_qty
            return True
        return False


def position_to_dict(pos: Position) -> Dict[str, Any]:
    """포지션 → JSON 저장용 dict (청산 폭 targets 포함, 봇 포지션 저장 파일)."""
    return asdict(pos)


def position_from_dict(data: Dict[str, Any]) -> Position:
    """저장 dict → 포지션. 모르는 키는 버린다(저장 형식이 나중에 늘어나도 읽게).

    Args:
        data: `position_to_dict` 결과 (qty·entry·entry_ts·peak 필수).

    Returns:
        Position.

    Raises:
        TypeError: 필수 필드가 없을 때.
        ValueError: 수량이 1 미만이거나 진입가가 0 이하일 때.
    """
    names = {f.name for f in fields(Position)}
    kw = {k: v for k, v in data.items() if k in names}
    t = kw.get("targets")
    if isinstance(t, dict):
        tnames = {f.name for f in fields(ExitTargets)}
        kw["targets"] = ExitTargets(**{k: v for k, v in t.items() if k in tnames})
    pos = Position(**kw)
    if int(pos.qty) < 1 or float(pos.entry) <= 0:
        raise ValueError(f"잘못된 포지션: {pos.qty}주 @ {pos.entry}")
    return pos


def simulate_fill(eng: ScalpEngine, decision: ScalpDecision, ts: float, price: float,
                  best_bid: Optional[float] = None, best_ask: Optional[float] = None,
                  optimistic: bool = False) -> Optional[Trade]:
    """결정을 곧바로 가상 체결로 엔진에 알린다 (재생 백테스트·섀도 매매 공용 체결 규칙).

    시장가 가정: 매수는 매도1, 매도는 매수1 호가에 체결한다. 호가가 없거나 optimistic 이면 현재가.
    주문 실패·부분 체결은 없다고 본다.

    Args:
        eng: 결정을 낸 엔진 (pending 이 서 있어야 한다).
        decision: 엔진 결정.
        ts: 틱 시각(epoch 초).
        price: 현재가.
        best_bid: 매수1 호가.
        best_ask: 매도1 호가.
        optimistic: True 면 항상 현재가 체결.

    Returns:
        매도면 기록된 `Trade`, 매수(신규·추가)면 None.
    """
    if decision.action == "BUY":
        eng.confirm_buy(decision.qty, price if optimistic or not best_ask else float(best_ask), ts)
        return None
    return eng.confirm_sell(price if optimistic or not best_bid else float(best_bid), ts, decision.reason)


def _day_of(ts: float) -> str:
    """epoch 초 → "YYYYMMDD" (일일 카운터 초기화 판단용)."""
    return _clock(ts)[0]


def summarize_trades(trades: List[Trade]) -> Dict[str, float]:
    """거래 목록 요약 (재생 백테스트·대시보드 출력용).

    Args:
        trades: 청산 기록.

    Returns:
        {"trades": 건수, "win_rate": 승률(%), "avg_net_pct": 평균 순수익률(%),
        "total_pnl": 손익 합(원, 반올림), "avg_hold_sec": 평균 보유 초,
        "avg_mfe_pct"/"avg_mae_pct": 평균 최대 유리·불리 이동(%)}. 빈 목록이면 모두 0.
    """
    if not trades:
        return {"trades": 0, "win_rate": 0.0, "avg_net_pct": 0.0, "total_pnl": 0.0, "avg_hold_sec": 0.0,
                "avg_mfe_pct": 0.0, "avg_mae_pct": 0.0}
    wins = [t for t in trades if t.net_pct > 0]
    return {
        "trades": len(trades),
        "win_rate": round(len(wins) / len(trades) * 100, 1),
        "avg_net_pct": round(sum(t.net_pct for t in trades) / len(trades), 4),
        "total_pnl": round(sum(t.pnl for t in trades), 0),
        "avg_hold_sec": round(sum(t.exit_ts - t.entry_ts for t in trades) / len(trades), 1),
        "avg_mfe_pct": round(sum(t.mfe_pct for t in trades) / len(trades), 4),
        "avg_mae_pct": round(sum(t.mae_pct for t in trades) / len(trades), 4),
    }
