"""
test_order.py
--------------------------------------------------------------------------
한국투자증권(KIS) Open API - 모의투자 현재가 조회 + 1주 매수 주문 테스트 스크립트

test_connection.py에서 만든 환경변수 로딩 / 토큰 발급 / 예외 처리 로직을 그대로 재사용합니다.
(이 파일과 test_connection.py는 같은 폴더에 있어야 하며, 같은 .env를 공유합니다.)

기능
    1. KODEX 200(종목코드 069500) 현재가 조회
       GET /uapi/domestic-stock/v1/quotations/inquire-price (tr_id: FHKST01010100)
    2. KODEX 200 1주 시장가 매수 주문
       POST /uapi/domestic-stock/v1/trading/order-cash (tr_id: VTTC0802U, 모의투자 현금매수)
    3. 주문 성공 시 주문번호(ODNO) 등 결과를 터미널에 출력
    4. HTTP 상태 코드 / API 레벨 오류(rt_cd != '0')에 대한 예외 처리 (test_connection.py와 동일한 방식)

실행
    python test_order.py

주의
    - 모의투자 서버에서 동작하며 실제 자금은 쓰이지 않지만, 모의계좌의 예수금과
      보유 종목 수량에는 실제로 반영됩니다. 스크립트를 여러 번 실행하면 그때마다
      1주씩 추가로 매수 주문이 들어갑니다.
    - 시장가 주문(ORD_DVSN="01")은 관례상 ORD_UNPR을 "0"으로 보냅니다.
      지정가로 주문하려면 아래 ORD_DVSN을 "00"으로, ORD_UNPR을 원하는 가격으로 바꾸세요.
    - 이 API는 주문 접수 결과(주문번호 등)만 반환합니다. 실제 체결 여부/체결가는
      "주식일별주문체결조회" 등 별도 API로 확인해야 합니다.
    - KIS Open API는 초당 호출건수 제한이 있습니다(실전 20건/초, 모의 5건/초 - 모의투자
      서버는 트래픽 처리 여력이 더 낮습니다). 토큰 발급→현재가 조회→주문을 연달아
      호출하면 "EGW00201(초당 거래건수를 초과하였습니다)" 오류가 날 수 있어, 각 호출
      사이에 짧은 대기 시간을 두고 해당 오류 발생 시 자동 재시도하도록 처리했습니다.
--------------------------------------------------------------------------
"""

import sys
import time

import requests

from test_connection import (
    ACCOUNT_NO,
    APP_KEY,
    APP_SECRET,
    BASE_URL,
    REQUEST_TIMEOUT,
    KISAPIError,
    _extract_error_message,
    check_env,
    get_access_token,
    split_account_no,
)

# 대상 종목: KODEX 200
STOCK_CODE = "069500"
ORDER_QTY = 1

# 시장가 매수 (지정가로 바꾸려면 "00" + ORD_UNPR에 희망 가격 지정)
ORD_DVSN = "01"  # 01: 시장가, 00: 지정가
ORD_UNPR = "0"  # 시장가 주문은 관례상 "0"

# 초당 호출건수 제한(모의투자 5건/초) 대응
API_CALL_INTERVAL = 0.5  # 연속 호출 사이 최소 대기 시간(초)
RATE_LIMIT_MSG_CODES = ("EGW00201",)  # 초당 거래건수 초과
MAX_RETRIES = 3
RETRY_DELAY_SEC = 1.5


def call_with_retry(func, *args, **kwargs):
    """
    EGW00201(초당 거래건수 초과)처럼 일시적인 오류가 발생하면
    잠깐 대기 후 자동으로 재시도한다. 그 외 오류는 즉시 그대로 올린다.
    """
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            return func(*args, **kwargs)
        except KISAPIError as e:
            is_rate_limited = any(code in str(e.message) for code in RATE_LIMIT_MSG_CODES)
            if is_rate_limited and attempt < MAX_RETRIES:
                print(
                    f"      -> 초당 거래건수 초과, {RETRY_DELAY_SEC}초 대기 후 "
                    f"재시도 ({attempt}/{MAX_RETRIES})"
                )
                time.sleep(RETRY_DELAY_SEC)
                continue
            raise


# --------------------------------------------------------------------------
# 1) 현재가 조회
# --------------------------------------------------------------------------
def get_current_price(access_token: str, stock_code: str) -> dict:
    """
    주식현재가 시세 API를 호출하여 현재가(stck_prpr) 등을 반환한다.
    tr_id: FHKST01010100 (실전/모의 공통으로 사용되는 시세 조회 tr_id)
    """
    url = f"{BASE_URL}/uapi/domestic-stock/v1/quotations/inquire-price"
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "authorization": f"Bearer {access_token}",
        "appkey": APP_KEY,
        "appsecret": APP_SECRET,
        "tr_id": "FHKST01010100",
        "custtype": "P",
    }
    params = {
        "FID_COND_MRKT_DIV_CODE": "J",  # J: KRX(주식/ETF)
        "FID_INPUT_ISCD": stock_code,
    }

    try:
        response = requests.get(
            url, headers=headers, params=params, timeout=REQUEST_TIMEOUT
        )
    except requests.exceptions.RequestException as exc:
        raise KISAPIError("N/A", f"네트워크 오류로 현재가 조회 요청 실패: {exc}") from exc

    if response.status_code != 200:
        raise KISAPIError(response.status_code, _extract_error_message(response))

    body = response.json()

    if body.get("rt_cd") != "0":
        raise KISAPIError(
            response.status_code, f"[{body.get('msg_cd')}] {body.get('msg1')}"
        )

    output = body.get("output") or {}
    if not output:
        raise KISAPIError(response.status_code, "output(현재가 정보)가 비어 있습니다.")

    return output


def print_price(stock_code: str, output: dict) -> None:
    """조회한 현재가 정보를 보기 좋게 출력한다."""
    stck_prpr = output.get("stck_prpr", "0")  # 주식 현재가
    prdy_vrss = output.get("prdy_vrss", "0")  # 전일 대비
    prdy_ctrt = output.get("prdy_ctrt", "0")  # 전일 대비율(%)

    print("\n===== 현재가 조회 결과 =====")
    print(f"종목코드   : {stock_code} (KODEX 200)")
    print(f"현재가     : {int(float(stck_prpr)):,} 원")
    print(f"전일 대비  : {prdy_vrss} ({prdy_ctrt}%)")
    print("=============================\n")


# --------------------------------------------------------------------------
# 2) 1주 매수 주문 (시장가)
# --------------------------------------------------------------------------
def place_buy_order(access_token: str, stock_code: str, qty: int = 1) -> dict:
    """
    주식주문(현금) API를 호출하여 매수 주문을 접수한다.
    tr_id: VTTC0802U (모의투자 현금매수)

    참고: 일부 계좌/주문 유형은 보안을 위해 /uapi/hashkey로 발급받은 해시값을
    'hashkey' 헤더에 추가로 실어야 할 수 있습니다. 일반적인 모의투자 현금 매수
    주문에서는 필수가 아니라 이 스크립트에서는 생략했습니다.
    """
    cano, acnt_prdt_cd = split_account_no(ACCOUNT_NO)

    url = f"{BASE_URL}/uapi/domestic-stock/v1/trading/order-cash"
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "authorization": f"Bearer {access_token}",
        "appkey": APP_KEY,
        "appsecret": APP_SECRET,
        "tr_id": "VTTC0802U",
        "custtype": "P",
    }
    body = {
        "CANO": cano,
        "ACNT_PRDT_CD": acnt_prdt_cd,
        "PDNO": stock_code,
        "ORD_DVSN": ORD_DVSN,
        "ORD_QTY": str(qty),
        "ORD_UNPR": ORD_UNPR,
    }

    try:
        response = requests.post(
            url, headers=headers, json=body, timeout=REQUEST_TIMEOUT
        )
    except requests.exceptions.RequestException as exc:
        raise KISAPIError("N/A", f"네트워크 오류로 매수 주문 요청 실패: {exc}") from exc

    if response.status_code != 200:
        raise KISAPIError(response.status_code, _extract_error_message(response))

    resp_body = response.json()

    if resp_body.get("rt_cd") != "0":
        raise KISAPIError(
            response.status_code,
            f"[{resp_body.get('msg_cd')}] {resp_body.get('msg1')}",
        )

    output = resp_body.get("output") or {}
    if not output:
        raise KISAPIError(response.status_code, "output(주문 결과 정보)가 비어 있습니다.")

    return output


def print_order_result(output: dict) -> None:
    """주문 접수 결과를 보기 좋게 출력한다."""
    odno = output.get("ODNO", "-")  # 주문번호
    ord_tmd = output.get("ORD_TMD", "-")  # 주문시각
    krx_fwdg_ord_orgno = output.get("KRX_FWDG_ORD_ORGNO", "-")  # 거래소전송주문조직번호

    print("\n===== 매수 주문 결과 (모의투자) =====")
    print(f"주문번호(ODNO)         : {odno}")
    print(f"주문시각               : {ord_tmd}")
    print(f"거래소전송주문조직번호 : {krx_fwdg_ord_orgno}")
    print("※ 실제 체결가/체결여부는 '주식일별주문체결조회' API로 별도 확인이 필요합니다.")
    print("======================================\n")


# --------------------------------------------------------------------------
# 메인 실행부
# --------------------------------------------------------------------------
def main() -> None:
    try:
        check_env()

        print("[1/3] 접근토큰(Access Token) 발급 요청 중...")
        token = call_with_retry(get_access_token)
        print("      -> 발급 성공")
        time.sleep(API_CALL_INTERVAL)

        print(f"[2/3] {STOCK_CODE}(KODEX 200) 현재가 조회 중...")
        price_output = call_with_retry(get_current_price, token, STOCK_CODE)
        print_price(STOCK_CODE, price_output)
        time.sleep(API_CALL_INTERVAL)

        print(f"[3/3] {STOCK_CODE}(KODEX 200) {ORDER_QTY}주 시장가 매수 주문 전송 중...")
        order_output = call_with_retry(place_buy_order, token, STOCK_CODE, ORDER_QTY)
        print_order_result(order_output)

    except KISAPIError as e:
        print(f"\n[API 오류] HTTP 상태 코드: {e.status_code}")
        print(f"[API 오류] 메시지: {e.message}\n")
        sys.exit(1)
    except RuntimeError as e:
        print(f"\n[설정 오류] {e}\n")
        sys.exit(1)
    except ValueError as e:
        print(f"\n[입력 오류] {e}\n")
        sys.exit(1)
    except Exception as e:  # 그 외 예기치 못한 오류
        print(f"\n[알 수 없는 오류] {type(e).__name__}: {e}\n")
        sys.exit(1)


if __name__ == "__main__":
    main()