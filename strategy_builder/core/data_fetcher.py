"""
데이터 조회 모듈

Applied Skills: skills/investment-strategy-framework.md
- API 호출 실패 시 빈 DataFrame 반환 (예외 발생 금지)
- 연속조회가 필요한 API는 자동 페이징 처리
"""

import logging
import math
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any, Optional, Tuple

import pandas as pd

import kis_auth as ka
from strategy_builder.core import kis_tr
from strategy_builder.envutil import env_float, env_int

logger = logging.getLogger(__name__)


def is_real_env(env_dv: str) -> bool:
    """env_dv 정규화: real/prod → 실전(True), demo/vps → 모의(False)

    실전/모의 판별은 반드시 이 함수로 한다(대소문자·공백 무시).

    Args:
        env_dv: 환경 구분 문자열.

    Returns:
        실전이면 True, 그 외(demo/vps/알 수 없는 값)는 False.
    """
    return str(env_dv).strip().lower() in ("real", "prod")


def _to_int(value: Any, default: int = 0) -> int:
    """KIS 응답 문자열("1,234", "12.0", "") → int. 변환 불가 시 default.

    Args:
        value: KIS 응답 값(문자열·숫자·None).
        default: None·빈 값·변환 불가일 때 돌려줄 값.

    Returns:
        소수점은 버린 정수.
    """
    if value is None:
        return default
    try:
        return int(float(str(value).replace(",", "").strip() or default))
    except (TypeError, ValueError, OverflowError):  # OverflowError: "inf"
        return default


def _to_float(value: Any, default: float = 0.0) -> float:
    """KIS 응답 문자열("1,234.5", "") → float. 변환 불가 시 default.

    Args:
        value: KIS 응답 값(문자열·숫자·None).
        default: None·빈 값·변환 불가일 때 돌려줄 값.

    Returns:
        변환된 실수.
    """
    if value is None:
        return default
    try:
        result = float(str(value).replace(",", "").strip() or default)
        return result if math.isfinite(result) else default  # "nan"·"inf" 는 _to_int 처럼 기본값
    except (TypeError, ValueError):
        return default


def tr_id_for(real_tr_id: str, env_dv: str) -> str:
    """실전 TR_ID(T로 시작) → 모의면 V 로 바꾼 TR_ID. 실전/모의 판별은 is_real_env 규칙

    Args:
        real_tr_id: 실전 TR_ID (예: "TTTC0802U").
        env_dv: 환경 구분 (real/prod/demo/vps).

    Returns:
        실전이면 그대로, 모의면 첫 글자를 V 로 바꾼 TR_ID.
    """
    return real_tr_id if is_real_env(env_dv) else "V" + real_tr_id[1:]


def account_params(trenv: Any) -> dict[str, str]:
    """계좌 조회·주문 공통 파라미터 (종합계좌번호 8자리 + 상품코드 2자리)

    Args:
        trenv: `ka.getTREnv()` 결과 (my_acct, my_prod 속성).

    Returns:
        {"CANO": 계좌번호, "ACNT_PRDT_CD": 상품코드}.
    """
    return {"CANO": trenv.my_acct, "ACNT_PRDT_CD": trenv.my_prod}


def _to_numeric_series(series: pd.Series) -> pd.Series:
    """KIS 응답 열 → 숫자 Series. 쉼표("1,000")를 지우고 변환하며, 숫자가 아닌 값은 NaN (0 으로 두면 지표가 왜곡됨)

    Args:
        series: 문자열·숫자가 섞인 응답 열.

    Returns:
        float/int Series (변환 불가 값은 NaN).
    """
    return pd.to_numeric(series.astype(str).str.replace(",", "", regex=False).str.strip(), errors="coerce")


def _assert_trenv_ready(context: str = "") -> bool:
    """_TRENV 초기화 여부 확인. 미초기화 시 에러 로그 기록 후 False 반환.

    Args:
        context: 로그에 붙일 호출 맥락 (예: "잔고 조회").

    Returns:
        인증 환경이 준비됐으면 True.
    """
    trenv = ka.getTREnv()
    if not hasattr(trenv, "my_url") or not trenv.my_url:
        logger.error(
            f"KIS API 미인증{f' ({context})' if context else ''}: "
            "재인증이 필요합니다."
        )
        return False
    return True


# =============================================================================
# 잔고 조회 캐시 (holdings + deposit 동일 엔드포인트 병합)
# =============================================================================

_balance_cache_lock = threading.Lock()
_balance_cache: dict[str, Any] = {
    "data": None,
    "timestamp": 0.0,  # 조회를 마친 시각 (TTL 기준)
    "started": 0.0,  # 조회를 시작한 시각 (fresh 요청 공유 기준)
    "env_dv": None,
}
_BALANCE_CACHE_TTL = 10  # 10초 캐시
# 호가 폴링의 초당 한도(EGW00201) 재시도: 1초 뒤 다음 조회가 대신하므로 짧게 한 번만. 예전엔 공용 3회(1+2+3초)라
# 그 종목이 6초 멈추고, 모든 호출을 1초씩 세운 뒤 쌓인 종목 조회가 한꺼번에 나가 다시 거부됐다(2026-10-19 실측).
_ORDERBOOK_RATE_RETRIES = env_int("KIS_ORDERBOOK_RATE_RETRIES", 1, 0, 10)
_ORDERBOOK_RATE_BACKOFF_SEC = env_float("KIS_ORDERBOOK_RATE_BACKOFF_SEC", 0.3, lo=0.05, hi=5.0)
# 동시에 만료된 캐시를 여러 스레드가 각자 조회하지 않도록 조회는 한 번에 하나 (EGW00215 원장 한도 예방)
_balance_fetch_lock = threading.Lock()
# 잔고 API 호출 사이 최소 간격(초). 실전 원장 한도(EGW00215)는 초당 한도와 별개라 종목 여러 개가
# 대조·주문 확인·킬 스위치 점검을 동시에 하면 걸린다 - 계좌 하나의 잔고 조회를 이 간격으로 줄 세운다.
_BALANCE_MIN_INTERVAL_SEC = env_float("KIS_BALANCE_MIN_INTERVAL_SEC", 1.0, lo=0.0, hi=10.0)
_balance_last_fetch = 0.0  # 마지막 잔고 API 호출이 끝난 시각 (monotonic)
# 캐시 세대: clear_balance_cache() 가 올린다. 주문 전에 시작된 조회 결과가 주문 후 캐시에 들어가는 것을 막는다.
_balance_gen = 0
# 실패한 잔고 조회 수와 마지막 실패의 환경 (실전 여부). 요청한 뒤에 이 수가 늘었으면(줄 서 기다리는 사이 앞 조회가 실패)
# 같은 실패를 받는다 - 예전엔 줄마다 다시 조회해, 장애 때 손절 직전 확인이 (간격 1초 + 타임아웃) × 대기 수만큼 늦어졌다.
# 시각이 아니라 수로 센다: Windows monotonic 은 15.6ms 단위라, 실패 직후의 새 요청이 같은 시각으로 찍혀 '기다리던 호출'로 오인된다
_balance_fail: tuple[int, Optional[bool]] = (0, None)


def _fetch_balance_raw(env_dv: str = "real") -> Optional[dict[str, Any]]:
    """잔고 API 1회 호출 후 원본 응답 반환 (output1 + output2)

    캐시 없는 블로킹 KIS 호출(TTTC8434R). 직접 부르지 말고 `_get_balance_cached` 를 거친다.

    Args:
        env_dv: 환경 구분 (TR_ID T/V 결정).

    Returns:
        {"output1": 종목별 잔고 list, "output2": 계좌 요약}. 미인증·API 실패 시 None.
    """
    if not _assert_trenv_ready("잔고 조회"):
        return None
    trenv = ka.getTREnv()
    tr_id = tr_id_for("TTTC8434R", env_dv)

    params = {
        **account_params(trenv),
        "AFHR_FLPR_YN": "N",
        "OFL_YN": "",
        "INQR_DVSN": "02",
        "UNPR_DVSN": "01",
        "FUND_STTL_ICLD_YN": "N",
        "FNCG_AMT_AUTO_RDPT_YN": "N",
        "PRCS_DVSN": "00",
        "CTX_AREA_FK100": "",
        "CTX_AREA_NK100": ""
    }

    res = ka._url_fetch(
        "/uapi/domestic-stock/v1/trading/inquire-balance",
        tr_id, "", params
    )

    if not res.isOK():
        return None

    body = res.getBody()
    return {"output1": body.output1, "output2": body.output2}


def _get_balance_cached(env_dv: str = "real", fresh: bool = False) -> Optional[dict[str, Any]]:
    """캐시된 잔고 원본 데이터 반환 (10초 TTL). 실패(None)는 캐시하지 않는다.

    여러 틱 스레드에서 동시에 불린다. 조회는 `_balance_fetch_lock` 으로 한 번에 하나만 하고
    (동시 만료 시 중복 조회 → EGW00215 방지), 호출 사이에 `_BALANCE_MIN_INTERVAL_SEC` 간격을 둔다.
    조회 중 `clear_balance_cache()` 로 세대가 바뀌면 결과를 돌려주되 캐시하지 않는다(주문 전 잔고가
    주문 후 10초간 남지 않게).

    ``fresh=True`` 는 '이 호출 이후에 시작된 조회' 결과만 받는다 (대조·주문 결과 확인·킬 스위치 청산).
    예전처럼 캐시를 지우고 각자 조회하지 않으므로, 여러 종목이 동시에 fresh 를 요청하면 줄을 서는
    동안 앞 스레드가 새로 받은 결과를 함께 쓴다 - 호출 수가 종목 수만큼 늘지 않는다.
    줄 서 있는 동안 앞 조회가 실패했으면(요청 뒤에 끝난 실패) 다시 묻지 않고 그 실패(None)를 돌려준다.

    Args:
        env_dv: 환경 구분. 캐시는 실전/모의 구분까지 같을 때만 쓴다.
        fresh: True 면 TTL 캐시를 쓰지 않고, 요청 시각 이후에 시작된 조회 결과를 쓴다.

    Returns:
        `_fetch_balance_raw` 형식의 dict, 실패 시 None.
    """
    global _balance_cache, _balance_last_fetch, _balance_fail
    is_real = is_real_env(env_dv)
    requested = time.monotonic()
    fails_before = _balance_fail[0]
    failed = object()  # 기다리는 동안 앞 조회가 실패했다는 표시

    def cached() -> Any:
        """유효한(같은 환경 + TTL 이내, fresh 면 요청 뒤 시작된 조회) 캐시 데이터, 기다리는 사이 실패했으면 failed, 없으면 None."""
        with _balance_cache_lock:
            if _balance_fail[1] == is_real and _balance_fail[0] > fails_before:
                return failed
            c = _balance_cache
            if c["data"] is None or c["env_dv"] != is_real:
                return None
            if fresh:
                return c["data"] if c["started"] >= requested else None
            return c["data"] if time.monotonic() - c["timestamp"] < _BALANCE_CACHE_TTL else None

    hit = cached()
    if hit is not None:
        return None if hit is failed else hit

    with _balance_fetch_lock:
        hit = cached()  # 기다리는 동안 다른 스레드가 받아왔으면(또는 실패했으면) 그 결과를 쓴다
        if hit is not None:
            return None if hit is failed else hit
        wait = _BALANCE_MIN_INTERVAL_SEC - (time.monotonic() - _balance_last_fetch)
        if _BALANCE_MIN_INTERVAL_SEC > 0 and wait > 0:
            time.sleep(wait)  # 원장 한도(EGW00215) 예방 - 잠금을 쥔 채 기다려 호출을 줄 세운다
        with _balance_cache_lock:
            gen = _balance_gen
        started = time.monotonic()
        try:
            data = _fetch_balance_raw(env_dv)
        finally:
            _balance_last_fetch = time.monotonic()
        with _balance_cache_lock:
            if data is None:
                _balance_fail = (_balance_fail[0] + 1, is_real)  # 줄 서 있던 호출이 같은 실패를 받게
            elif gen == _balance_gen:  # 조회 중에 무효화(주문)됐으면 캐시하지 않음
                _balance_cache = {"data": data, "timestamp": time.monotonic(), "started": started,
                                  "env_dv": is_real}
    return data


def clear_balance_cache() -> None:
    """잔고 캐시 강제 삭제 (주문 후 등)

    캐시 세대도 올려서, 지금 진행 중인 조회 결과가 캐시에 들어가지 않게 한다.
    """
    global _balance_cache, _balance_gen
    with _balance_cache_lock:
        _balance_cache = {"data": None, "timestamp": 0.0, "started": 0.0, "env_dv": None}
        _balance_gen += 1


# =============================================================================
# 일봉 데이터 조회
# =============================================================================

def get_daily_prices(
    stock_code: str,
    days: int = 100,
    env_dv: str = "real"
) -> pd.DataFrame:
    """
    일봉 데이터를 조회하여 정규화된 DataFrame 반환

    Args:
        stock_code: 종목코드 (6자리)
        days: 조회 기간 (일)
        env_dv: 환경 구분 (real/demo)

    Returns:
        DataFrame with columns:
        - date: 날짜 (YYYYMMDD)
        - open: 시가
        - high: 고가
        - low: 저가
        - close: 종가
        - volume: 거래량

    Note:
        skill: API 실패 시 빈 DataFrame 반환
    """
    if not _assert_trenv_ready(f"일봉 조회 {stock_code}"):
        return pd.DataFrame()

    try:
        # 영업일 days 개를 확보하려면 달력일로 약 1.5배 + 여유가 필요 (API는 최대 100봉 반환)
        end_date = datetime.now().strftime("%Y%m%d")
        start_date = (datetime.now() - timedelta(days=int(days * 1.5) + 20)).strftime("%Y%m%d")

        # TR_ID 설정 (시세 조회는 실전/모의 공통)
        tr_id = "FHKST03010100"

        params = {
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_INPUT_ISCD": stock_code,
            "FID_INPUT_DATE_1": start_date,
            "FID_INPUT_DATE_2": end_date,
            "FID_PERIOD_DIV_CODE": "D",
            "FID_ORG_ADJ_PRC": "0"  # 수정주가
        }

        res = ka._url_fetch(
            "/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice",
            tr_id, "", params
        )

        if not res.isOK():
            logger.warning(f"API 호출 실패: {stock_code}")
            return pd.DataFrame()

        df = pd.DataFrame(res.getBody().output2)

        if df.empty:
            logger.warning(f"데이터 없음: {stock_code}")
            return pd.DataFrame()

        # 정규화
        df = df.rename(columns={
            "stck_bsop_date": "date",
            "stck_oprc": "open",
            "stck_hgpr": "high",
            "stck_lwpr": "low",
            "stck_clpr": "close",
            "acml_vol": "volume"
        })

        # 필요한 컬럼만 선택 (API가 빈 dict 행을 섞어 보내는 경우 대비)
        df = df.reindex(columns=["date", "open", "high", "low", "close", "volume"]).copy()
        df = df.dropna(subset=["date"])
        df = df[df["date"].astype(str).str.strip() != ""]

        # 숫자형 변환
        for col in ["open", "high", "low", "close", "volume"]:
            df[col] = _to_numeric_series(df[col])

        # 날짜순 정렬 (과거 → 최근)
        df = df.sort_values("date").reset_index(drop=True)

        # 요청한 일수만큼만 반환
        return df.tail(days).reset_index(drop=True)

    except Exception as e:
        logger.error(f"데이터 조회 에러 ({stock_code}): {e}", exc_info=True)
        return pd.DataFrame()


DAILY_COLUMNS = ["date", "open", "high", "low", "close", "volume"]


def get_daily_range(stock_code: str, start: str, end: str, env_dv: str = "real",
                    max_pages: int = 120) -> Optional[tuple[str, pd.DataFrame]]:
    """
    기간 일봉 (FHKST03010100 수정주가, 1회 최대 100봉 - end 부터 거슬러 이어받기). 연구용 장기 데이터 수집.

    Args:
        stock_code: 종목코드 (6자리)
        start: 시작일 YYYYMMDD (포함)
        end: 종료일 YYYYMMDD (포함)
        env_dv: 환경 구분 (시세 TR 은 실전/모의 공통이라 현재는 쓰지 않음)
        max_pages: 조회 횟수 상한 (100봉 × 120 = 약 48년).

    Returns:
        (종목명, DAILY_COLUMNS 열 DataFrame 과거→최근). 상장 전 구간은 비어 있을 뿐이다.
        조회가 하나라도 실패하거나, start 에 닿기 전에 max_pages 를 다 쓰면 None
        (앞이 잘리거나 중간이 빈 시계열을 성공으로 저장하지 않게).
    """
    if not _assert_trenv_ready(f"기간 일봉 조회 {stock_code}"):
        return None
    try:
        name, rows = "", {}
        hi = end
        for _ in range(max(1, max_pages)):
            params = {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": stock_code, "FID_INPUT_DATE_1": start,
                      "FID_INPUT_DATE_2": hi, "FID_PERIOD_DIV_CODE": "D", "FID_ORG_ADJ_PRC": "0"}
            res = ka._url_fetch("/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice",
                                "FHKST03010100", "", params)
            if not res.isOK():
                logger.info(f"기간 일봉 조회 실패: {stock_code} ~{hi}")
                return None
            body = res.getBody()
            name = name or str((getattr(body, "output1", None) or {}).get("hts_kor_isnm", "")).strip()
            got = []
            for row in body.output2 or []:
                day = str(row.get("stck_bsop_date", "")).strip()
                close = _to_float(row.get("stck_clpr"))
                if not day or not (start <= day <= hi) or close <= 0:
                    continue
                got.append(day)
                rows[day] = [day, _to_float(row.get("stck_oprc")), _to_float(row.get("stck_hgpr")),
                             _to_float(row.get("stck_lwpr")), close, _to_int(row.get("acml_vol"))]
            if not got or min(got) <= start:
                break
            # 받은 날짜는 모두 hi 이하라 다음 쪽은 항상 더 과거 (무한 반복 없음)
            hi = (datetime.strptime(min(got), "%Y%m%d") - timedelta(days=1)).strftime("%Y%m%d")
        else:
            logger.warning(f"기간 일봉 조회 {stock_code}: 조회 {max_pages}회 상한에 걸려 {start} 까지 못 받음 (~{hi})")
            return None
        return name, pd.DataFrame([rows[k] for k in sorted(rows)], columns=DAILY_COLUMNS)
    except Exception as e:
        logger.error(f"기간 일봉 조회 에러 ({stock_code}): {e}", exc_info=True)
        return None


# =============================================================================
# 현재가 조회
# =============================================================================

def get_current_price(
    stock_code: str,
    env_dv: str = "real"
) -> dict[str, Any]:
    """
    현재가 시세 조회 (FHKST01010100, 블로킹 KIS 호출)

    Args:
        stock_code: 종목코드 (6자리)
        env_dv: 환경 구분 (real/demo)

    Returns:
        dict with keys:
        - price: 현재가
        - change: 전일대비
        - change_rate: 전일대비율
        - high: 고가
        - low: 저가
        - volume: 거래량
        - trade_value: 누적 거래대금(원)
        - w52_high: 52주 최고가
        - w52_low: 52주 최저가

    Note:
        skill: API 실패 시 빈 dict 반환
    """
    if not _assert_trenv_ready(f"현재가 조회 {stock_code}"):
        return {}

    try:
        tr_id = "FHKST01010100"

        params = {
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_INPUT_ISCD": stock_code
        }

        res = ka._url_fetch(
            "/uapi/domestic-stock/v1/quotations/inquire-price",
            tr_id, "", params
        )

        if not res.isOK():
            logger.warning(f"현재가 조회 실패: {stock_code}")
            return {}

        output = res.getBody().output or {}

        return {
            "price": _to_int(output.get("stck_prpr")),
            "change": _to_int(output.get("prdy_vrss")),
            "change_rate": _to_float(output.get("prdy_ctrt")),
            "high": _to_int(output.get("stck_hgpr")),
            "low": _to_int(output.get("stck_lwpr")),
            "volume": _to_int(output.get("acml_vol")),
            "trade_value": _to_int(output.get("acml_tr_pbmn")),
            "w52_high": _to_int(output.get("w52_hgpr")),
            "w52_low": _to_int(output.get("w52_lwpr")),
        }

    except Exception as e:
        logger.error(f"현재가 조회 에러 ({stock_code}): {e}", exc_info=True)
        return {}


# =============================================================================
# 잔고 조회
# =============================================================================

def get_holdings(env_dv: str = "real") -> pd.DataFrame:
    """보유 종목 잔고 (조회 실패도 빈 DataFrame - 실패와 무보유를 구분하려면 get_holdings_checked)

    Args:
        env_dv: 환경 구분 (real/demo 또는 prod/vps)

    Returns:
        `get_holdings_checked` 와 같은 컬럼의 DataFrame. 무보유·실패 모두 빈 DataFrame.
    """
    df = get_holdings_checked(env_dv)
    return pd.DataFrame() if df is None else df


def get_holdings_checked(env_dv: str = "real", fresh: bool = False) -> Optional[pd.DataFrame]:
    """
    보유 종목 잔고 조회 (캐시 사용 - get_deposit와 동일 엔드포인트)

    대조·주문 결과 확인·킬 스위치 청산처럼 '조회 실패'와 '0주'를 구분해야 하는 곳은 이 함수만 쓴다.
    캐시 만료 시 블로킹 KIS 호출을 한다.

    Args:
        env_dv: 환경 구분 (real/demo 또는 prod/vps)
        fresh: True 면 호출 이후에 시작된 조회 결과만 쓴다 (`_get_balance_cached` 참고).

    Returns:
        DataFrame with columns:
        - stock_code: 종목코드
        - stock_name: 종목명
        - quantity: 보유수량
        - avg_price: 평균단가
        - current_price: 현재가
        - eval_amount: 평가금액
        - profit_loss: 평가손익
        - profit_rate: 수익률
        조회 실패 시 None (보유 없음은 빈 DataFrame)
    """
    try:
        raw = _get_balance_cached(env_dv, fresh=fresh)

        if raw is None:
            logger.warning("잔고 조회 실패")
            return None

        df = pd.DataFrame(raw["output1"])

        if df.empty:
            return pd.DataFrame()

        # 정규화
        df = df.rename(columns={
            "pdno": "stock_code",
            "prdt_name": "stock_name",
            "hldg_qty": "quantity",
            "pchs_avg_pric": "avg_price",
            "prpr": "current_price",
            "evlu_amt": "eval_amount",
            "evlu_pfls_amt": "profit_loss",
            "evlu_pfls_rt": "profit_rate"
        })

        df = df.reindex(columns=[
            "stock_code", "stock_name", "quantity", "avg_price",
            "current_price", "eval_amount", "profit_loss", "profit_rate"
        ]).copy()

        # 숫자형 변환 ("1,234" 같은 값도 _to_int/_to_float 규칙으로)
        for col in ["quantity", "avg_price", "current_price", "eval_amount", "profit_loss"]:
            df[col] = df[col].map(_to_int)
        df["profit_rate"] = df["profit_rate"].map(_to_float)

        # 보유수량 0 제외
        df = df[df["quantity"] > 0]

        return df.reset_index(drop=True)

    except Exception as e:
        logger.error(f"잔고 조회 에러: {e}", exc_info=True)
        return None


# =============================================================================
# 매수가능금액 조회
# =============================================================================

def get_buyable_amount(
    stock_code: str,
    price: int,
    env_dv: str = "real"
) -> dict[str, int]:
    """
    매수가능금액/수량 조회 (TTTC8908R, 블로킹 KIS 호출, 캐시 없음)

    Args:
        stock_code: 종목코드
        price: 주문단가 (시장가 조회 시 현재가 입력)
        env_dv: 환경 구분 (real/demo 또는 prod/vps)

    Returns:
        dict with keys:
        - amount: 매수가능금액 (미수 미사용)
        - quantity: 매수가능수량 (미수 미사용)
        미인증·API 실패·예외 시 {"amount": 0, "quantity": 0} (빈 dict 가 아님). 실패와 0원을 가려야 하면
        `get_buyable_amount_checked`.
    """
    got = get_buyable_amount_checked(stock_code, price, env_dv)
    return got if got is not None else {"amount": 0, "quantity": 0}


def get_buyable_amount_checked(stock_code: str, price: int, env_dv: str = "real") -> Optional[dict[str, int]]:
    """매수가능금액/수량 조회 - `get_buyable_amount` 와 같고 실패(미인증·API 실패·예외)는 None (0원과 구분).

    Args:
        stock_code: 종목코드.
        price: 주문단가.
        env_dv: 환경 구분.

    Returns:
        {"amount": 매수가능금액, "quantity": 매수가능수량}, 실패면 None.
    """
    if not _assert_trenv_ready(f"매수가능 조회 {stock_code}"):
        return None

    try:
        trenv = ka.getTREnv()
        tr_id = tr_id_for("TTTC8908R", env_dv)

        params = {
            **account_params(trenv),
            "PDNO": stock_code,
            "ORD_UNPR": str(price),
            "ORD_DVSN": "01",  # 시장가 기준
            "CMA_EVLU_AMT_ICLD_YN": "N",
            "OVRS_ICLD_YN": "N"
        }

        res = ka._url_fetch(
            "/uapi/domestic-stock/v1/trading/inquire-psbl-order",
            tr_id, "", params
        )

        if not res.isOK():
            logger.warning(f"매수가능 조회 실패: {stock_code}")
            return None

        output = res.getBody().output or {}

        return {
            "amount": _to_int(output.get("nrcvb_buy_amt")),
            "quantity": _to_int(output.get("nrcvb_buy_qty")),
        }

    except Exception as e:
        logger.error(f"매수가능 조회 에러 ({stock_code}): {e}", exc_info=True)
        return None


# =============================================================================
# 예수금 조회
# =============================================================================

def get_deposit(env_dv: str = "real") -> dict[str, int]:
    """
    예수금 및 계좌 요약 조회 (캐시 사용 - get_holdings와 동일 엔드포인트)

    Args:
        env_dv: 환경 구분 (real/demo 또는 prod/vps)

    Returns:
        dict with keys:
        - deposit: 예수금총금액
        - total_eval: 총평가금액
        - purchase_amount: 매입금액합계
        - eval_amount: 평가금액합계
        - profit_loss: 평가손익합계

    Note:
        skill: API 실패 시 빈 dict 반환
    """
    try:
        raw = _get_balance_cached(env_dv)

        if raw is None:
            logger.warning("예수금 조회 실패")
            return {}

        # output2: 계좌 요약 정보
        output2 = raw["output2"]

        if isinstance(output2, list) and len(output2) > 0:
            summary = output2[0]
        elif isinstance(output2, dict):
            summary = output2
        else:
            logger.warning("예수금 데이터 형식 오류")
            return {}

        return {
            "deposit": _to_int(summary.get("dnca_tot_amt")),
            "total_eval": _to_int(summary.get("tot_evlu_amt")),
            "purchase_amount": _to_int(summary.get("pchs_amt_smtl_amt")),
            "eval_amount": _to_int(summary.get("evlu_amt_smtl_amt")),
            "profit_loss": _to_int(summary.get("evlu_pfls_smtl_amt")),
        }

    except Exception as e:
        logger.error(f"예수금 조회 에러: {e}", exc_info=True)
        return {}


# =============================================================================
# 호가 정보 조회
# =============================================================================

def get_orderbook(
    stock_code: str,
    env_dv: str = "real"
) -> dict[str, Any]:
    """
    주식 호가 정보 조회 (10단계 호가)

    FHKST01010200 블로킹 호출. 폴링 매니저가 `asyncio.to_thread` 로 매 주기 부른다.

    Args:
        stock_code: 종목코드 (6자리)
        env_dv: 환경 구분 (real/demo 또는 prod/vps)

    Returns:
        dict with keys:
        - stock_code: 종목코드
        - stock_name: 종목명
        - current_price: 현재가
        - ask_prices: 매도호가 10단계 (list[int])
        - ask_volumes: 매도잔량 10단계 (list[int])
        - bid_prices: 매수호가 10단계 (list[int])
        - bid_volumes: 매수잔량 10단계 (list[int])
        - total_ask_volume: 총 매도잔량
        - total_bid_volume: 총 매수잔량
        - expected_price: 예상체결가
        - expected_volume: 예상체결량

    Note:
        skill: API 실패 시 빈 dict 반환
    """
    if not _assert_trenv_ready(f"호가 조회 {stock_code}"):
        return {}

    try:
        tr_id = "FHKST01010200"

        params = {
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_INPUT_ISCD": stock_code
        }

        res = ka._url_fetch(
            "/uapi/domestic-stock/v1/quotations/inquire-asking-price-exp-ccn",
            tr_id, "", params,
            rate_retries=_ORDERBOOK_RATE_RETRIES, rate_backoff=_ORDERBOOK_RATE_BACKOFF_SEC,
        )

        if not res.isOK():
            if getattr(res, "sent", True) is not True:  # 네트워크 실패 - kis_auth 가 이미 남겼다 (끊기면 요약)
                logger.debug("호가 조회 실패: %s (네트워크)", stock_code)
            else:
                logger.warning("호가 조회 실패: %s [%s] %s", stock_code, res.getErrorCode(), res.getErrorMessage())
            return {}

        body = res.getBody()
        output1 = body.output1 or {}  # 호가 정보
        output2 = body.output2 or {}  # 예상체결 정보

        # 호가 데이터 파싱 (10단계)
        ask_prices = [_to_int(output1.get(f"askp{i}")) for i in range(1, 11)]
        ask_volumes = [_to_int(output1.get(f"askp_rsqn{i}")) for i in range(1, 11)]
        bid_prices = [_to_int(output1.get(f"bidp{i}")) for i in range(1, 11)]
        bid_volumes = [_to_int(output1.get(f"bidp_rsqn{i}")) for i in range(1, 11)]

        # 현재가: 예상체결(output2.stck_prpr) → 없으면 최우선 매도/매수호가 중간값으로 대체
        current_price = _to_int(output2.get("stck_prpr"))
        if current_price <= 0:
            if ask_prices[0] > 0 and bid_prices[0] > 0:
                current_price = (ask_prices[0] + bid_prices[0]) // 2
            else:
                current_price = ask_prices[0] or bid_prices[0]

        return {
            "stock_code": stock_code,
            "stock_name": output1.get("hts_kor_isnm", ""),
            "current_price": current_price,
            "ask_prices": ask_prices,
            "ask_volumes": ask_volumes,
            "bid_prices": bid_prices,
            "bid_volumes": bid_volumes,
            "total_ask_volume": _to_int(output1.get("total_askp_rsqn")),
            "total_bid_volume": _to_int(output1.get("total_bidp_rsqn")),
            "expected_price": _to_int(output2.get("antc_cnpr")),
            "expected_volume": _to_int(output2.get("antc_cnqn")),
        }

    except Exception as e:
        logger.error(f"호가 조회 에러 ({stock_code}): {e}", exc_info=True)
        return {}


# =============================================================================
# 당일 1분봉 (초단타 지표 워밍업용)
# =============================================================================

def get_intraday_minutes(stock_code: str, env_dv: str = "real", pages: int = 1) -> list[tuple[datetime, float]]:
    """
    오늘 정규장 1분봉 종가 최근 최대 30×pages 개 (FHKST03010200, 과거→최근).

    초단타 엔진 지표 워밍업용 블로킹 호출. 한 번에 30개씩 오므로 pages 번까지 이어서 더 과거를 받는다
    (스테이지 1 국면의 60분 비교는 2쪽). 09:00 봉에 닿으면 멈춘다.

    Args:
        stock_code: 종목코드 (6자리)
        env_dv: 환경 구분 (시세 TR 은 실전/모의 공통이라 현재는 쓰지 않음)
        pages: 조회 횟수 상한 (1 이상).

    Returns:
        [(봉 시각 datetime, 종가), ...]. 오늘 날짜·09:00~15:30·현재 이전인 봉만 (모의서버가
        전일 시간외 봉을 섞어 주는 경우가 있어 날짜 필드로 거른다). 첫 조회가 실패하면 빈 리스트,
        이어 받기가 실패하면 그때까지 받은 것.
    """
    if not _assert_trenv_ready(f"분봉 조회 {stock_code}"):
        return []
    try:
        now = datetime.now()
        today = now.strftime("%Y%m%d")
        out: list[tuple[datetime, float]] = []
        hour = now.strftime("%H%M%S")
        for _ in range(max(1, pages)):
            params = {
                "FID_ETC_CLS_CODE": "",
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_INPUT_ISCD": stock_code,
                "FID_INPUT_HOUR_1": hour,
                "FID_PW_DATA_INCU_YN": "Y",
            }
            res = ka._url_fetch("/uapi/domestic-stock/v1/quotations/inquire-time-itemchartprice",
                                "FHKST03010200", "", params)
            if not res.isOK():
                logger.info(f"분봉 조회 실패: {stock_code}")
                break
            got = []
            for row in res.getBody().output2 or []:
                day, hhmmss = str(row.get("stck_bsop_date", "")), str(row.get("stck_cntg_hour", ""))
                price = _to_float(row.get("stck_prpr"))
                if day != today or not ("090000" <= hhmmss <= "153000") or price <= 0:
                    continue
                t = datetime.strptime(day + hhmmss, "%Y%m%d%H%M%S")
                if t <= now:
                    got.append((t, price))
            if not got:
                break
            out += got
            earliest = min(got)[0]
            if earliest.strftime("%H%M%S") <= "090000":
                break
            hour = (earliest - timedelta(minutes=1)).strftime("%H%M%S")
        return sorted(set(out))
    except Exception as e:
        logger.error(f"분봉 조회 에러 ({stock_code}): {e}", exc_info=True)
        return []


MINUTE_BAR_COLUMNS = ["t", "open", "high", "low", "close", "volume", "acml_tr_pbmn"]  # logs/<env>/bars CSV 열


def get_minutes_on(stock_code: str, day: str, env_dv: str = "real", max_pages: int = 8) -> Optional[pd.DataFrame]:
    """
    과거 하루치 정규장 1분봉 (FHKST03010230 주식일별분봉, 1회 최대 120개 - 15:30 부터 거슬러 이어받기).

    연구용 과거 데이터 수집 블로킹 호출. KIS 서버는 분봉을 최대 1년 보관한다.

    Args:
        stock_code: 종목코드 (6자리)
        day: 날짜 YYYYMMDD
        env_dv: 환경 구분 (시세 TR 은 실전/모의 공통이라 현재는 쓰지 않음)
        max_pages: 조회 횟수 상한 (하루 381봉 = 4쪽).

    Returns:
        MINUTE_BAR_COLUMNS 열의 DataFrame (t=HHMMSS, 과거→최근, 09:00~15:30). 휴장일·보관 기간 밖이면 빈
        DataFrame. 반쪽짜리 하루를 저장하지 않게 None 을 돌려주는 경우: 조회가 하나라도 실패, 아직 끝나지 않은 오늘
        (15:35 전)·미래 날짜, 09:00 에 닿기 전에 쪽 수 상한·진전 없음으로 멈춤. 09:00 전에 이어받기 쪽이 비면
        그날 그보다 이른 봉이 없는 것(10:00 개장 등)으로 보고 받은 만큼 돌려준다.
    """
    if not _assert_trenv_ready(f"일별 분봉 조회 {stock_code}"):
        return None
    now = datetime.now()
    if day > now.strftime("%Y%m%d") or (day == now.strftime("%Y%m%d") and now.strftime("%H%M%S") < "153500"):
        logger.info(f"일별 분봉 조회 보류: {stock_code} {day} - 장이 끝나지 않은 날")
        return None
    try:
        rows: dict[str, list[Any]] = {}
        hour = "153000"
        complete = False
        for _ in range(max(1, max_pages)):
            params = {
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_INPUT_ISCD": stock_code,
                "FID_INPUT_HOUR_1": hour,
                "FID_INPUT_DATE_1": day,
                "FID_PW_DATA_INCU_YN": "N",
                "FID_FAKE_TICK_INCU_YN": "",
            }
            res = ka._url_fetch("/uapi/domestic-stock/v1/quotations/inquire-time-dailychartprice",
                                "FHKST03010230", "", params)
            if not res.isOK():
                logger.info(f"일별 분봉 조회 실패: {stock_code} {day}")
                return None
            got = []
            for row in res.getBody().output2 or []:
                hhmmss = str(row.get("stck_cntg_hour", ""))
                close = _to_float(row.get("stck_prpr"))
                if str(row.get("stck_bsop_date", "")) != day or not ("090000" <= hhmmss <= "153000") or close <= 0:
                    continue
                got.append(hhmmss)
                rows[hhmmss] = [hhmmss, _to_float(row.get("stck_oprc")), _to_float(row.get("stck_hgpr")),
                                _to_float(row.get("stck_lwpr")), close, _to_int(row.get("cntg_vol")),
                                _to_int(row.get("acml_tr_pbmn"))]
            if not got or min(got) <= "090000":  # 빈 쪽 = 그보다 이른 봉 없음 (휴장일이면 rows 도 비어 있음)
                complete = True
                break
            earliest = datetime.strptime(day + min(got), "%Y%m%d%H%M%S")
            nxt = (earliest - timedelta(minutes=1)).strftime("%H%M%S")
            if nxt >= hour:  # 진전 없음 (같은 쪽 반복) - 무한 반복 방지
                break
            hour = nxt
        if not complete:
            logger.info(f"일별 분봉 조회 중단: {stock_code} {day} - 09:00 까지 받지 못함 ({min(rows, default='-')} 부터)")
            return None
        return pd.DataFrame([rows[k] for k in sorted(rows)], columns=MINUTE_BAR_COLUMNS)
    except Exception as e:
        logger.error(f"일별 분봉 조회 에러 ({stock_code} {day}): {e}", exc_info=True)
        return None


def get_day_anchor(stock_code: str, env_dv: str = "real") -> Tuple[Optional[float], Optional[float]]:
    """오늘 시가와 전일 종가 (일봉 조회 한 번 - 오늘 행의 시가, 오늘 앞 마지막 행의 종가). 블로킹 호출.

    스테이지 1 일간 하락(시가 대비)과 시장 스탠스(전일 종가 대비)가 쓴다. 일봉은 수정주가라 분배락 날 전일 종가가
    분배금만큼 조정돼 있을 수 있다.

    Args:
        stock_code: 종목코드 (6자리)
        env_dv: 환경 구분

    Returns:
        (시가, 전일 종가) - 각각 없거나(오늘 행 없음 = 장 전·휴일, 앞 행 없음) 0 이하·조회 실패면 None.
    """
    df = get_daily_prices(stock_code, 5, env_dv)
    if df.empty or "date" not in df:
        return None, None
    dates = df["date"].astype(str)
    today = datetime.now().strftime("%Y%m%d")

    def last_positive(rows: pd.DataFrame, col: str) -> Optional[float]:
        """rows 의 col 마지막 값 (열·행이 없거나 0 이하면 None)."""
        if col not in rows or rows.empty:
            return None
        price = _to_float(rows[col].iloc[-1])
        return price if price > 0 else None

    return last_positive(df[dates == today], "open"), last_positive(df[dates < today], "close")


# =============================================================================
# 뉴스 제목 / 투자자 매매동향 (AI 검토기 입력용, 실패 시 빈 결과)
# =============================================================================

def get_news_titles(stock_code: str, env_dv: str = "real", limit: int = 10) -> list[dict[str, str]]:
    """
    종목 관련 최신 뉴스/공시 제목 조회 (FHKST01011800, 종합 시황/공시 제목)

    Args:
        stock_code: 종목코드 (6자리)
        env_dv: 환경 구분 (시세 TR 은 실전/모의 공통이라 현재는 쓰지 않음)
        limit: 최대 건수

    Returns:
        [{"date": "YYYYMMDD", "time": "HHMMSS", "title": str}, ...] 최신순, 최대 limit 건.
        모의투자 미지원·실패 시 빈 리스트.
    """
    if not _assert_trenv_ready(f"뉴스 조회 {stock_code}"):
        return []
    try:
        params = {
            "FID_NEWS_OFER_ENTP_CODE": "",
            "FID_COND_MRKT_CLS_CODE": "",
            "FID_INPUT_ISCD": stock_code,
            "FID_TITL_CNTT": "",
            "FID_INPUT_DATE_1": "",
            "FID_INPUT_HOUR_1": "",
            "FID_RANK_SORT_CLS_CODE": "",
            "FID_INPUT_SRNO": "",
        }
        res = ka._url_fetch("/uapi/domestic-stock/v1/quotations/news-title", "FHKST01011800", "", params)
        if not res.isOK():
            logger.info(f"뉴스 조회 실패(모의투자 미지원일 수 있음): {stock_code}")
            return []
        rows = res.getBody().output or []
        if isinstance(rows, dict):
            rows = [rows]
        items = []
        for row in rows:
            title = str(row.get("hts_pbnt_titl_cntt") or row.get("titl_cntt") or "").strip()
            if title:
                items.append({
                    "date": str(row.get("data_dt", "")),
                    "time": str(row.get("data_tm", "")),
                    "title": title,
                })
            if len(items) >= limit:
                break
        return items
    except Exception as e:
        logger.error(f"뉴스 조회 에러 ({stock_code}): {e}", exc_info=True)
        return []


def get_investor_flows(stock_code: str, env_dv: str = "real", days: int = 5) -> pd.DataFrame:
    """
    종목별 투자자 순매수 수량 (FHKST01010900, 최근 영업일 순)

    당일 행은 오지 않거나 빈 값이라 직전 영업일까지가 기준이다.

    Args:
        stock_code: 종목코드 (6자리)
        env_dv: 환경 구분 (시세 TR 은 실전/모의 공통이라 현재는 쓰지 않음)
        days: 최대 행 수

    Returns:
        DataFrame[date, individual, foreign, institution] 과거→최근 정렬, 최대 days 행.
        실패 시 빈 DataFrame.
    """
    if not _assert_trenv_ready(f"투자자 동향 조회 {stock_code}"):
        return pd.DataFrame()
    try:
        params = {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": stock_code}
        res = ka._url_fetch("/uapi/domestic-stock/v1/quotations/inquire-investor", "FHKST01010900", "", params)
        if not res.isOK():
            logger.info(f"투자자 동향 조회 실패: {stock_code}")
            return pd.DataFrame()
        df = pd.DataFrame(res.getBody().output or [])
        if df.empty:
            return pd.DataFrame()
        df = df.rename(columns={
            "stck_bsop_date": "date",
            "prsn_ntby_qty": "individual",
            "frgn_ntby_qty": "foreign",
            "orgn_ntby_qty": "institution",
        }).reindex(columns=["date", "individual", "foreign", "institution"])
        df = df.dropna(subset=["date"])
        # 장중 당일 행은 수량이 빈 문자열로 오는 경우가 있어 숫자 변환 후 결측 행 제거
        for col in ("individual", "foreign", "institution"):
            df[col] = df[col].map(_to_int_or_none)
        df = df.dropna(subset=["foreign", "institution"])
        df = df.sort_values("date").tail(days).reset_index(drop=True)
        return df
    except Exception as e:
        logger.error(f"투자자 동향 조회 에러 ({stock_code}): {e}", exc_info=True)
        return pd.DataFrame()


def _to_int_or_none(value: Any) -> Optional[int]:
    """`_to_int` 와 같되 None·빈 값·변환 불가를 0 이 아니라 None 으로 (결측 행을 거르기 위해)."""
    if value is None or str(value).strip() == "":
        return None
    try:
        return int(float(str(value).replace(",", "")))
    except (TypeError, ValueError, OverflowError):
        return None


# =============================================================================
# 휴장일 조회
# =============================================================================

def get_is_trading_day(date_str: str, env_dv: str = "real") -> Optional[bool]:
    """
    국내 휴장일 조회(CTCA0903R)로 해당 일자의 개장 여부를 반환

    Args:
        date_str: 조회 일자 (YYYYMMDD)
        env_dv: 환경 구분. 이 API는 실전투자 전용이라 모의(demo/vps)에서는 None 반환

    Returns:
        True(개장일) / False(휴장일) / None(조회 불가 - 호출부에서 평일 기준 등으로 대체)
    """
    if not is_real_env(env_dv):
        return None
    if not _assert_trenv_ready("휴장일 조회"):
        return None

    try:
        params = {
            "BASS_DT": date_str,
            "CTX_AREA_NK": "",
            "CTX_AREA_FK": "",
        }
        res = ka._url_fetch("/uapi/domestic-stock/v1/quotations/chk-holiday", "CTCA0903R", "", params)
        if not res.isOK():
            logger.warning(f"휴장일 조회 실패: {date_str}")
            return None

        output = res.getBody().output or []
        for row in output:
            if str(row.get("bass_dt", "")) == date_str:
                return str(row.get("opnd_yn", "")).upper() == "Y"
        return None

    except Exception as e:
        logger.error(f"휴장일 조회 에러 ({date_str}): {e}", exc_info=True)
        return None


# =============================================================================
# 주문·체결 조회 (주식일별주문체결조회)
# =============================================================================

DAILY_CCLD_MAX_PAGES = 30  # 연속조회 쪽 상한 (한 쪽 = 모의 15건 / 실전 100건)


def _daily_ccld(env_dv: str, day: date, ccld_dvsn: str,
                new_tr: Optional[bool] = None) -> Optional[tuple[list[dict[str, Any]], dict[str, Any]]]:
    """하루치 주문·체결 목록을 연속조회까지 모두 받는다 (블로킹 KIS 호출, 쪽마다 _url_fetch 의 호출 간격).

    응답 헤더 tr_cont 가 M/F 면 다음 쪽이 있다 - 받은 CTX_AREA_FK100/NK100 과 tr_cont "N" 으로 이어 묻는다.
    예전엔 첫 쪽만 읽어, 모의(쪽당 15건)에서 그날 주문이 많으면 미체결 주문이 안 보일 수 있었다.

    Args:
        env_dv: 환경 구분.
        day: 조회 날짜.
        ccld_dvsn: 00 전체 / 01 체결 / 02 미체결.
        new_tr: True/False 면 .env 플래그와 관계없이 새/예전 TR_ID (kis_tr.daily_ccld_tr).

    Returns:
        (output1 행 목록, 마지막 쪽 output2 합계). 어느 쪽이든 실패하면 None (일부만 받은 목록을 전부로 쓰지 않게).
    """
    trenv = ka.getTREnv()
    is_real = is_real_env(env_dv)
    params = {
        **account_params(trenv),
        "INQR_STRT_DT": day.strftime("%Y%m%d"),
        "INQR_END_DT": day.strftime("%Y%m%d"),
        "SLL_BUY_DVSN_CD": "00",  # 전체
        "INQR_DVSN": "00",  # 역순
        "PDNO": "",  # 전체 종목
        "CCLD_DVSN": ccld_dvsn,
        "ORD_GNO_BRNO": "",
        "ODNO": "",
        "INQR_DVSN_3": "00",
        "INQR_DVSN_1": "",
        "CTX_AREA_FK100": "",
        "CTX_AREA_NK100": "",
        **kis_tr.daily_ccld_extra(is_real, new_tr),
    }
    tr_id = tr_id_for(kis_tr.daily_ccld_tr(is_real, new_tr), env_dv)  # 예전 TTTC8001R / 새 TTTC0081R (.env KIS_NEW_TR_IDS)
    rows: list[dict[str, Any]] = []
    summary: dict[str, Any] = {}
    tr_cont = ""
    for _ in range(DAILY_CCLD_MAX_PAGES):
        res = ka._url_fetch("/uapi/domestic-stock/v1/trading/inquire-daily-ccld", tr_id, tr_cont, params)
        if not res.isOK():
            return None
        body = res.getBody()
        if body.output1 is not None and not isinstance(body.output1, list):
            logger.warning("주문·체결 조회 응답 형식 오류 (output1 이 목록이 아님)")
            return None
        rows.extend(r for r in (body.output1 or []) if isinstance(r, dict))
        if isinstance(body.output2, dict):
            summary = body.output2
        if getattr(res.getHeader(), "tr_cont", None) not in ("M", "F"):
            return rows, summary
        params["CTX_AREA_FK100"] = getattr(body, "ctx_area_fk100", "") or ""
        params["CTX_AREA_NK100"] = getattr(body, "ctx_area_nk100", "") or ""
        tr_cont = "N"
    logger.warning("주문·체결 조회가 %d쪽을 넘어 나머지는 읽지 않았습니다 (%s)", DAILY_CCLD_MAX_PAGES, day)
    return rows, summary


def get_daily_fills(env_dv: str = "real", day: Optional[date] = None,
                    new_tr: Optional[bool] = None) -> Optional[dict[str, Any]]:
    """하루 실제 체결 내역 (주문별 체결 수량·평균가, 블로킹 KIS 호출 - 장 마감 대조용).

    Args:
        env_dv: 환경 구분.
        day: 날짜 (None 이면 오늘).
        new_tr: True/False 면 플래그와 관계없이 새/예전 체결 조회 TR_ID (지난 날짜 채우기는 새 TR - scripts/fetch_fills).

    Returns:
        {"fills": [{date, time(주문 시각), order_no, side(BUY/SELL), code, name, qty, price(체결 평균가), amount,
        order_qty, order_type}], "summary": {"fees_est"(KIS 추정 수수료·세금 합계), "ccld_amt"(체결 금액 합계)}}.
        체결 0주 주문(취소·미체결)은 뺀다. 조회 실패 None. 주문 IP 등 필요 없는 필드는 싣지 않는다.
    """
    if not _assert_trenv_ready("체결 내역 조회"):
        return None
    day = day or datetime.now().date()
    try:
        got = _daily_ccld(env_dv, day, "01", new_tr)
    except Exception as e:
        logger.error("체결 내역 조회 에러 (%s): %s", day, e, exc_info=True)
        return None
    if got is None:
        logger.warning("체결 내역 조회 실패 (%s)", day)
        return None
    rows, summary = got
    fills = []
    for r in rows:
        qty = _to_int(r.get("tot_ccld_qty"))
        if qty <= 0:
            continue
        tmd = str(r.get("ord_tmd") or "").rjust(6, "0")
        fills.append({
            "date": day.isoformat(), "time": f"{tmd[0:2]}:{tmd[2:4]}:{tmd[4:6]}", "order_no": str(r.get("odno") or ""),
            "side": "SELL" if str(r.get("sll_buy_dvsn_cd")) == "01" else "BUY", "code": str(r.get("pdno") or ""),
            "name": str(r.get("prdt_name") or ""), "qty": qty, "price": _to_float(r.get("avg_prvs")),
            "amount": _to_int(r.get("tot_ccld_amt")), "order_qty": _to_int(r.get("ord_qty")),
            "order_type": str(r.get("ord_dvsn_name") or ""),
        })
    return {"fills": fills, "summary": {"fees_est": _to_int(summary.get("prsm_tlex_smtl")),
                                        "ccld_amt": _to_int(summary.get("tot_ccld_amt"))}}


def get_pending_orders(env_dv: str = "real") -> tuple[pd.DataFrame, bool]:
    """
    미체결 주문 목록 조회 (주식일별주문체결조회 CCLD_DVSN=02 미체결, 당일, 연속조회 포함, 블로킹 KIS 호출)

    Args:
        env_dv: 환경 구분 (real/demo 또는 prod/vps)

    Returns:
        tuple[DataFrame, bool]: (미체결 목록, API 성공 여부)
        API 실패 시 (empty DataFrame, False), 성공(0건 포함) 시 True
    """
    if not _assert_trenv_ready("미체결 주문 조회"):
        return pd.DataFrame(), False

    try:
        got = _daily_ccld(env_dv, datetime.now().date(), "02")
        if got is None:
            logger.warning("미체결 주문 조회 실패")
            return pd.DataFrame(), False

        df = pd.DataFrame(got[0])

        if df.empty:
            return pd.DataFrame(), True
        
        df = df.rename(columns={
            "odno": "order_no",
            "ord_orgno": "org_no",
            "pdno": "stock_code",
            "prdt_name": "stock_name",
            "sll_buy_dvsn_cd_name": "order_type",
            "ord_qty": "order_qty",
            "ord_unpr": "order_price",
            "tot_ccld_qty": "filled_qty",
            "rmn_qty": "unfilled_qty",
            "ord_tmd": "order_time"
        })

        # 필요한 컬럼만 선택
        columns = [
            "order_no", "org_no", "stock_code", "stock_name", "order_type",
            "order_qty", "order_price", "filled_qty", "unfilled_qty", "order_time"
        ]
        df = df[[col for col in columns if col in df.columns]]
        
        # 숫자형 변환
        for col in ["order_qty", "order_price", "filled_qty", "unfilled_qty"]:
            if col in df.columns:
                df[col] = _to_numeric_series(df[col])
        
        # 미체결 수량이 0보다 큰 것만 필터
        if "unfilled_qty" in df.columns:
            df = df[df["unfilled_qty"] > 0]
        
        return df.reset_index(drop=True), True

    except Exception as e:
        logger.error(f"미체결 주문 조회 에러: {e}", exc_info=True)
        return pd.DataFrame(), False


# =============================================================================
# 주문 취소
# =============================================================================

def cancel_order(
    order_no: str,
    stock_code: str,
    qty: int,
    org_no: str = "",
    env_dv: str = "real"
) -> dict[str, Any]:
    """
    주문 취소

    Args:
        order_no: 주문번호
        stock_code: 종목코드 (현재 요청에는 쓰지 않음)
        qty: 취소수량 (QTY_ALL_ORD_YN=Y 라 잔량 전부 취소)
        org_no: 주문 조직번호 (KRX_FWDG_ORD_ORGNO, 미체결 조회의 org_no)
        env_dv: 환경 구분 (real/demo 또는 prod/vps)
        
    Returns:
        dict with keys:
        - success: 취소 성공 여부
        - order_no: 취소된 주문번호
        - message: 결과 메시지
        
    Note:
        skill: API 실패 시 success=False 반환
    """
    if not _assert_trenv_ready(f"주문 취소 {order_no}"):
        return {"success": False, "order_no": order_no, "message": "재인증이 필요합니다"}

    try:
        trenv = ka.getTREnv()
        tr_id = tr_id_for("TTTC0013U", env_dv)

        params = {
            **account_params(trenv),
            "KRX_FWDG_ORD_ORGNO": org_no,
            "ORGN_ODNO": order_no,
            "ORD_DVSN": "00",
            "RVSE_CNCL_DVSN_CD": "02",
            "ORD_QTY": str(qty),
            "ORD_UNPR": "0",
            "QTY_ALL_ORD_YN": "Y",
            "EXCG_ID_DVSN_CD": "KRX",
        }
        
        logger.info(f"주문 취소 요청: tr_id={tr_id}, order_no={order_no}, org_no='{org_no}'")
        res = ka._url_fetch(
            "/uapi/domestic-stock/v1/trading/order-rvsecncl",
            tr_id, "", params, postFlag=True
        )
        if not res.isOK():
            body = res.getBody()
            error_msg = getattr(body, 'msg1', None) or "취소 실패"
            logger.warning(f"주문 취소 실패: {order_no} - {error_msg}")
            return {
                "success": False,
                "order_no": order_no,
                "message": str(error_msg)
            }
        
        output = res.getBody().output or {}  # 접수(OK)됐는데 output 이 없으면 원래 주문번호로 성공 처리

        return {
            "success": True,
            "order_no": output.get("ODNO", order_no),
            "message": "주문이 취소되었습니다"
        }
        
    except Exception as e:
        logger.error(f"주문 취소 에러 ({order_no}): {e}", exc_info=True)
        return {
            "success": False,
            "order_no": order_no,
            "message": str(e)
        }

