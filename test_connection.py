"""
test_connection.py
--------------------------------------------------------------------------
한국투자증권(KIS) Open API - 모의투자(Virtual Trading) 연결 테스트 스크립트

기능
    1. .env 파일에서 APP_KEY, APP_SECRET, ACCOUNT_NO 로드
    2. OAuth2 접근토큰(Access Token) 발급 (POST /oauth2/tokenP)
    3. 발급받은 토큰으로 계좌 예수금 / 주문가능금액 조회 후 터미널에 출력
       (GET /uapi/domestic-stock/v1/trading/inquire-balance)
    4. HTTP 상태 코드와 에러 메시지를 명확히 출력하는 예외 처리

사전 준비
    1) 패키지 설치
         pip install requests python-dotenv
    2) 이 파일과 같은 폴더에 .env 파일 생성 (.env.example 참고)
         APP_KEY=발급받은_모의투자_앱키
         APP_SECRET=발급받은_모의투자_앱시크릿
         ACCOUNT_NO=12345678-01     # 계좌번호 8자리-상품코드 2자리
    3) 실행
         python test_connection.py

참고
    - 모의투자 앱키/시크릿은 실전투자용과 별개로, KIS Developers 포탈
      (https://apiportal.koreainvestment.com) 의 "모의투자" 메뉴에서 신청합니다.
    - 접근토큰 유효기간은 24시간이며, 짧은 시간 내에 반복 발급을 시도하면
      제한 오류가 발생할 수 있습니다.
    - 아래 tr_id(VTTC8434R)는 모의투자 전용입니다. 실전투자로 전환하려면
      BASE_URL과 tr_id(TTTC8434R)를 함께 바꿔야 합니다.
--------------------------------------------------------------------------
"""

import os
import sys

import requests
from dotenv import load_dotenv

# --------------------------------------------------------------------------
# 환경 변수 로드
# --------------------------------------------------------------------------
load_dotenv()

APP_KEY = os.getenv("APP_KEY")
APP_SECRET = os.getenv("APP_SECRET")
ACCOUNT_NO = os.getenv("ACCOUNT_NO")

# 모의투자(Virtual Trading System) 서버 주소
BASE_URL = "https://openapivts.koreainvestment.com:29443"
REQUEST_TIMEOUT = 10  # seconds

class KISAPIError(Exception):
    """KIS API 호출 실패 시 발생시키는 예외 (HTTP 상태 코드 + 에러 메시지 포함)"""

    def __init__(self, status_code, message):
        self.status_code = status_code
        self.message = message
        super().__init__(f"HTTP {status_code} - {message}")

def check_env() -> None:
    """.env에서 필수 값이 모두 로드되었는지 확인"""
    missing = [
        name
        for name, value in (
            ("APP_KEY", APP_KEY),
            ("APP_SECRET", APP_SECRET),
            ("ACCOUNT_NO", ACCOUNT_NO),
        )
        if not value
    ]
    if missing:
        raise RuntimeError(
            f".env 파일에 다음 값이 없습니다: {', '.join(missing)}. "
            ".env.example을 참고하여 .env 파일을 작성해주세요."
        )

def split_account_no(account_no: str):
    """
    '12345678-01' 또는 '1234567801' 형태의 계좌번호를
    CANO(종합계좌번호, 8자리) / ACNT_PRDT_CD(계좌상품코드, 2자리)로 분리한다.
    """
    account_no = account_no.strip()
    if "-" in account_no:
        cano, acnt_prdt_cd = account_no.split("-", 1)
    elif len(account_no) == 10:
        cano, acnt_prdt_cd = account_no[:8], account_no[8:]
    elif len(account_no) == 8:
        cano, acnt_prdt_cd = account_no, "01"
    else:
        raise ValueError(
            f"ACCOUNT_NO 형식을 인식할 수 없습니다: '{account_no}' (예: '12345678-01')"
        )
    return cano.strip(), acnt_prdt_cd.strip()

def _extract_error_message(response: requests.Response) -> str:
    """실패 응답 바디에서 에러 메시지를 사람이 읽기 좋은 형태로 추출한다."""
    try:
        body = response.json()
    except ValueError:
        return response.text or "(빈 응답 본문)"

    # KIS는 보통 msg1(설명 메시지) 또는 msg_cd(에러 코드)를 내려준다.
    if "msg_cd" in body or "msg1" in body:
        return f"[{body.get('msg_cd', '-')}] {body.get('msg1', '메시지 없음')}"
    return body.get("error_description") or body.get("error") or str(body)

# --------------------------------------------------------------------------
# 1) OAuth2 접근토큰(Access Token) 발급
# --------------------------------------------------------------------------
def get_access_token() -> str:
    """모의투자 서버에서 OAuth2 접근토큰을 발급받아 반환한다."""
    url = f"{BASE_URL}/oauth2/tokenP"
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/plain",
        "charset": "UTF-8",
    }
    payload = {
        "grant_type": "client_credentials",
        "appkey": APP_KEY,
        "appsecret": APP_SECRET,
    }

    try:
        response = requests.post(
            url, headers=headers, json=payload, timeout=REQUEST_TIMEOUT
        )
    except requests.exceptions.RequestException as exc:
        raise KISAPIError("N/A", f"네트워크 오류로 토큰 발급 요청 실패: {exc}") from exc

    if response.status_code != 200:
        raise KISAPIError(response.status_code, _extract_error_message(response))

    access_token = response.json().get("access_token")
    if not access_token:
        raise KISAPIError(response.status_code, "응답에 access_token 필드가 없습니다.")

    return access_token


# --------------------------------------------------------------------------
# 2) 계좌 예수금 / 주문가능금액 조회
# --------------------------------------------------------------------------
def get_deposit_balance(access_token: str) -> dict:
    """
    주식잔고조회 API를 호출하여 계좌 요약 정보(output2)를 반환한다.
    tr_id: VTTC8434R (모의투자) / 실전투자는 TTTC8434R 사용
    """
    cano, acnt_prdt_cd = split_account_no(ACCOUNT_NO)

    url = f"{BASE_URL}/uapi/domestic-stock/v1/trading/inquire-balance"
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "authorization": f"Bearer {access_token}",
        "appkey": APP_KEY,
        "appsecret": APP_SECRET,
        "tr_id": "VTTC8434R",
        "custtype": "P",  # 개인 고객
    }
    params = {
        "CANO": cano,
        "ACNT_PRDT_CD": acnt_prdt_cd,
        "AFHR_FLPR_YN": "N",
        "OFL_YN": "",
        "INQR_DVSN": "01",
        "UNPR_DVSN": "01",
        "FUND_STTL_ICLD_YN": "N",
        "FNCG_AMT_AUTO_RDPT_YN": "N",
        "PRCS_DVSN": "00",
        "CTX_AREA_FK100": "",
        "CTX_AREA_NK100": "",
    }

    try:
        response = requests.get(
            url, headers=headers, params=params, timeout=REQUEST_TIMEOUT
        )
    except requests.exceptions.RequestException as exc:
        raise KISAPIError("N/A", f"네트워크 오류로 잔고 조회 요청 실패: {exc}") from exc

    if response.status_code != 200:
        raise KISAPIError(response.status_code, _extract_error_message(response))

    body = response.json()

    # HTTP 상태는 200이어도 rt_cd != '0'이면 API 레벨 오류임
    if body.get("rt_cd") != "0":
        raise KISAPIError(
            response.status_code, f"[{body.get('msg_cd')}] {body.get('msg1')}"
        )

    output2 = body.get("output2") or []
    if not output2:
        raise KISAPIError(response.status_code, "output2(계좌 요약 정보)가 비어 있습니다.")

    return output2[0]


def print_balance(summary: dict) -> None:
    """예수금 / 주문가능금액을 보기 좋게 출력한다."""

    def to_int(value):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return 0

    dnca_tot_amt = to_int(summary.get("dnca_tot_amt"))  # 예수금총금액
    prvs_rcdl_excc_amt = to_int(summary.get("prvs_rcdl_excc_amt"))  # 가수도정산금액(주문가능현금)

    print("\n===== 계좌 예수금 조회 결과 (모의투자) =====")
    print(f"예수금총금액             : {dnca_tot_amt:,} 원")
    print(f"주문가능금액(가수도정산금액) : {prvs_rcdl_excc_amt:,} 원")
    print("=============================================\n")


# --------------------------------------------------------------------------
# 메인 실행부
# --------------------------------------------------------------------------
def main() -> None:
    try:
        check_env()

        print("[1/2] 접근토큰(Access Token) 발급 요청 중...")
        token = get_access_token()
        print("      -> 발급 성공")

        print("[2/2] 계좌 예수금 조회 중...")
        summary = get_deposit_balance(token)
        print_balance(summary)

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