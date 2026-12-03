# -*- coding: utf-8 -*-
# ====|  (REST) 접근 토큰 / (Websocket) 웹소켓 접속키 발급 에 필요한 API 호출 샘플 아래 참고하시기 바랍니다.  |=====================
# ====|  API 호출 공통 함수 포함                                  |=====================
"""KIS Open API 인증·REST 호출 공통 계층 (KIS 공식 샘플 kis_auth.py 기반).

- 설정: ``config/kis_devlp.yaml`` (``KIS_CONFIG_DIR`` 로 폴더 변경 가능). 앱키·시크릿·계좌번호가
  들어 있으므로 내용을 출력하지 않는다.
- 토큰: 서버(prod/vps)별 파일 ``config/KIS{YYYYMMDD}-{svr}`` 에 캐시하고, 실제 만료 시각
  - ``_TOKEN_MARGIN`` 이 지나면 재발급한다. 발급은 ``_auth_lock`` 으로 직렬화한다.
- REST: 모든 호출은 ``_url_fetch`` 를 지난다 (스레드 간 rate limit, 타임아웃, 초당 한도·토큰
  만료 재시도, 모의투자 TR_ID T/J/C→V 치환). 실패는 예외 대신 ``APIRespError`` 로 돌려준다.
- 웹소켓(``auth_ws`` / ``KISWebSocket`` 등)은 샘플 호환용이며 봇은 REST 폴링을 쓴다.

주의: 이 모듈을 import 하면 설정 파일을 읽고 config 폴더를 만든다. ``auth()`` 는 실제 KIS 토큰을
발급(알림톡 발송)하므로 테스트에서는 ``tests/conftest.py`` 의 가짜 모듈을 쓴다.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import re
import threading
import time
from base64 import b64decode
from collections import Counter, deque, namedtuple
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from io import StringIO
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

# pip install requests (패키지설치)
import requests
import urllib3

# 웹 소켓 모듈을 선언한다.
import websockets

# pip install PyYAML (패키지설치)
import yaml
from Crypto.Cipher import AES

# pip install pycryptodome
from Crypto.Util.Padding import unpad

from strategy_builder.envutil import env_float, env_int

def clearConsole() -> int:
    """콘솔 화면 지우기 (샘플 호환, 봇에서는 사용하지 않음). os.system 종료 코드 반환"""
    return os.system("cls" if os.name in ("nt", "dos") else "clear")

key_bytes = 32
# config_root = os.path.join(os.path.expanduser("~"), "KIS", "config")
# 설정/토큰 폴더: 기본은 이 파일 옆의 config/ (환경변수 KIS_CONFIG_DIR 로 변경 가능). git 에서는 제외됨
config_root = os.environ.get(
    "KIS_CONFIG_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "config")
)
os.makedirs(config_root, exist_ok=True)
# token_tmp = config_root + 'KIS000000'  # 토큰 로컬저장시 파일 이름 지정, 파일이름을 토큰값이 유추가능한 파일명은 삼가바랍니다.
# token_tmp = config_root + 'KIS' + datetime.today().strftime("%Y%m%d%H%M%S")  # 토큰 로컬저장시 파일명 년월일시분초
# 예전 공용 토큰 파일 이름 (읽기 호환용). 실제 저장은 token_path(svr) 로 서버별로 한다.
token_tmp = os.path.join(
    config_root, f"KIS{datetime.today().strftime('%Y%m%d')}"
)

# 앱키, 앱시크리트, 토큰, 계좌번호 등 저장관리, 자신만의 경로와 파일명으로 설정하시기 바랍니다.
# pip install PyYAML (패키지설치)
with open(os.path.join(config_root, "kis_devlp.yaml"), encoding="UTF-8") as f:
    _cfg = yaml.load(f, Loader=yaml.FullLoader)

# KIS 서버 주소 기본값 (kis_devlp.yaml 에 prod/vps/ops/vops 키가 없으면 이 값을 사용)
_DEFAULT_URLS = {
    "prod": "https://openapi.koreainvestment.com:9443",
    "vps": "https://openapivts.koreainvestment.com:29443",
    "ops": "ws://ops.koreainvestment.com:21000",
    "vops": "ws://ops.koreainvestment.com:31000",
}
for _k, _v in _DEFAULT_URLS.items():
    _cfg.setdefault(_k, _v)

_TRENV = tuple()
_last_auth_time = datetime.now()
_last_auth_ws_time = datetime.now()
_token_expiry = None  # 현재 토큰의 실제 만료 시각 (auth() 가 채움)
_next_auth_attempt = 0.0  # 재발급 실패 후 다음 시도 가능 시각(monotonic) - 요청마다 발급 폭주 방지
# 토큰 발급 거부 중 잠시 뒤 다시 시도하면 되는 코드 (EGW00133: 접근토큰 발급은 1분당 1회)
_AUTH_TRANSIENT_CODES = ("EGW00133",)
# 마지막 auth() 실패 원인 (auth_failure() 참고) - 봇 시작이 일시 장애(다시 시도)와 앱키·설정 문제(멈춤)를 가른다
_last_auth_failure: Optional[Dict[str, Any]] = None
_auth_lock = threading.RLock()  # 토큰 발급 직렬화 (대시보드·봇·틱 스레드가 동시에 발급하면 1분 1회 제한에 걸림)
_TOKEN_MARGIN = timedelta(minutes=10)  # 만료 이만큼 전이면 재발급
_AUTH_RETRY_SEC = 60.0
_TOKEN_EXPIRED_CODES = ("EGW00123", "EGW00121")  # 만료 / 유효하지 않은 토큰
_last_auth_svr = "prod"
_last_auth_product = _cfg["my_prod"]
_autoReAuth = False
_DEBUG = False
_isPaper = False
_smartSleep = 0.1
# 운영 조정값 (.env 로 바꿀 수 있음, 잘못된 값이면 기본값)
_REQUEST_TIMEOUT = env_float("KIS_TIMEOUT_SEC", 10, 1, 120)  # REST 호출 응답 타임아웃(초)
# 연결 타임아웃(초) - 응답 타임아웃과 따로 짧게: 인터넷이 끊기면 10초가 아니라 몇 초 안에 실패로 안다
_CONNECT_TIMEOUT = env_float("KIS_CONNECT_TIMEOUT_SEC", 3, 0.5, 30)
# 토큰 발급 타임아웃(초) - 모의투자 서버는 발급에 15초 이상 걸리기도 한다
_AUTH_TIMEOUT = env_float("KIS_AUTH_TIMEOUT_SEC", 30, 5, 300)
_RATE_LIMIT_RETRIES = env_int("KIS_RATE_LIMIT_RETRIES", 3, 0, 10)  # 초당 거래건수 초과 재시도 횟수
# 요청 하나가 이만큼(초) 걸리면 어디서 걸렸는지 경고로 남긴다. 폴링 주기가 1초라 2초 넘게 걸린 요청이 3초 넘는 틱 공백을 만든다
_SLOW_REQUEST_SEC = 2.0
# 호출 최소 간격(초): 실전 초당 20건, 모의 초당 5건 한도보다 여유 있게. 초당 호출 초과가 잦으면 늘린다
_MIN_INTERVAL = {"prod": env_float("KIS_MIN_INTERVAL_REAL", 0.05, 0.01, 5),
                 "vps": env_float("KIS_MIN_INTERVAL_DEMO", 0.5, 0.05, 5)}
# 서버별 kis_devlp.yaml 앱키·시크릿 키 이름
_SVR_KEYS = {"prod": ("my_app", "my_sec"), "vps": ("paper_app", "paper_sec")}
_SECRET_HEADERS = {"appkey", "appsecret", "authorization", "approval_key", "secretkey"}


def _svr_keys(svr: str) -> Tuple[str, str]:
    """svr → (앱키 이름, 시크릿 이름). prod/vps 가 아니면 ValueError"""
    try:
        return _SVR_KEYS[svr]
    except KeyError:
        raise ValueError(f"svr must be 'prod' or 'vps', got {svr!r}") from None


def _masked(headers: Mapping[str, Any]) -> Dict[str, Any]:
    """디버그 출력용: 앱키·시크릿·토큰을 가린 헤더"""
    return {k: ("***" if k.lower() in _SECRET_HEADERS else v) for k, v in dict(headers).items()}
_RATE_LIMIT_CODES = ("EGW00201", "EGW00215")  # 게이트웨이 한도 / 원장(계좌) 한도
# 주문(POST)은 처리 전 거부가 확실한 게이트웨이 한도만 재시도한다 (원장 한도는 조회에서만 관측됨)
_RATE_LIMIT_CODES_POST = ("EGW00201",)

# Rate Limiter: 모든 REST API 호출을 직렬화하여 초당 제한 준수 (실전 20건/초, 모의 5건/초)
_rate_lock = threading.Lock()
_last_api_call_time = 0.0
# 원장(계좌) 한도 EGW00215 뒤 계좌 계열(trading/) 호출을 다시 보낼 수 있는 시각 - 이 한도는 계좌 단위라
# 시세 조회까지 함께 멈추지 않는다 (예전엔 잔고 조회 한 번의 백오프가 모든 종목 시세·주문을 1~3초씩 세웠다)
_LEDGER_PREFIX = "/uapi/domestic-stock/v1/trading/"
_ledger_next_call = 0.0
# 최근 원장(trading/) 호출 (보낸 시각, 경로) - EGW00215 경고에 직전 호출을 적는 진단용. 실전 잔고 조회는
# 잔고끼리 1초 간격인데도 하루 167~224건 거부돼(2026-10-20·21) 다른 원장 호출과 겹치는지 확인하려고 남긴다
_LEDGER_TRACE_MAX = 16
_LEDGER_TRACE_SEC = 3.0
_ledger_calls: deque = deque(maxlen=_LEDGER_TRACE_MAX)

# 조회(GET)는 연결을 다시 쓰는 세션으로 (매 요청 DNS·TCP·TLS·인증서 묶음 읽기를 하지 않게 - 실전 폴링 주기가
# 목표 1초 대신 1.3~1.6초였다). 재시도는 하지 않는다(실패 처리는 _url_fetch 가). 주문(POST)은 _http_post 참고
_http_query = requests.Session()
_http_adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=16, max_retries=0)
_http_query.mount("https://", _http_adapter)
_http_query.mount("http://", _http_adapter)


def _http_get(url: str, **kwargs: Any) -> requests.Response:
    """조회(GET) 한 번 - 연결을 다시 쓰는 공용 세션 (테스트는 이 함수를 바꾼다)."""
    return _http_query.get(url, **kwargs)


def _http_post(url: str, **kwargs: Any) -> requests.Response:
    """주문 등(POST) 한 번 - 매번 새 연결.

    오래 쉬던 재사용 연결이 서버 쪽에서 끊긴 채로 주문을 보내면 '접수됐는지 모름' 이 되므로, 드문 주문은 새 연결의
    비용(수백 ms)을 감수한다.
    """
    return requests.post(url, **kwargs)


_ACCOUNT_IN_URL = (re.compile(r"(CANO=)\d+"), re.compile(r"(ACNT_PRDT_CD=)\d+"))


def _mask_account(text: str) -> str:
    """로그용: URL 쿼리의 계좌번호(CANO)·상품코드를 가린다 (예외 문구에 요청 URL 이 통째로 들어간다)."""
    text = _ACCOUNT_IN_URL[0].sub(r"\1****", text)
    return _ACCOUNT_IN_URL[1].sub(r"\1**", text)

# 기본 헤더값 정의
_base_headers = {
    "Content-Type": "application/json",
    "Accept": "text/plain",
    "charset": "UTF-8",
    "User-Agent": _cfg["my_agent"],
}


# 토큰 발급 받아 저장 (토큰값, 토큰 유효시간,1일, 6시간 이내 발급신청시는 기존 토큰값과 동일, 발급시 알림톡 발송)
def token_path(svr: str = "prod", day: Optional[str] = None) -> str:
    """서버별 토큰 캐시 파일: config/KIS{YYYYMMDD}-{svr}.
    실전·모의 대시보드를 동시에 띄워도 서로의 토큰을 덮어쓰지 않도록 서버별로 나눈다.
    날짜는 호출 시점 기준 (자정을 넘겨 실행해도 오늘 파일을 쓴다).

    Args:
        svr: 'prod'(실전) 또는 'vps'(모의). 검증하지 않고 파일명에 그대로 쓴다.
        day: 'YYYYMMDD'. None 이면 오늘.

    Returns:
        토큰 캐시 파일의 절대 경로.
    """
    day = day or datetime.today().strftime("%Y%m%d")
    return os.path.join(config_root, f"KIS{day}-{svr}")


def save_token(my_token: str, my_expired: str, svr: str = "prod") -> None:
    """토큰을 로컬 파일에 저장. svr 을 함께 기록해 실전/모의 토큰이 섞이지 않게 한다.

    Args:
        my_token: 발급받은 access token.
        my_expired: 만료 시각 문자열 'YYYY-MM-DD HH:MM:SS' (KIS 응답 access_token_token_expired).
        svr: 'prod' 또는 'vps'.

    Raises:
        ValueError: my_expired 형식이 맞지 않을 때.
        OSError: 파일을 쓸 수 없을 때 (호출부 _auth 가 잡아 메모리 토큰으로 계속 진행).
    """
    valid_date = datetime.strptime(my_expired, "%Y-%m-%d %H:%M:%S")
    with open(token_path(svr), "w", encoding="utf-8") as f:
        f.write(f"token: {my_token}\n")
        f.write(f"valid-date: {valid_date}\n")
        f.write(f"svr: {svr}\n")


# 토큰 확인 (토큰값, 토큰 유효시간_1일, 6시간 이내 발급신청시는 기존 토큰값과 동일, 발급시 알림톡 발송)
def read_token(svr: str = "prod") -> Optional[str]:
    """저장된 토큰이 유효하고 같은 서버(svr)용이면 반환, 아니면 None.
    서버별 파일(KIS날짜-svr)을 먼저 보고, 없으면 예전 공용 파일(KIS날짜)도 확인한다.

    Args:
        svr: 'prod' 또는 'vps'.

    Returns:
        토큰 문자열. 파일이 없거나 깨졌거나, 다른 서버용이거나, 만료 _TOKEN_MARGIN 이내면 None.
    """
    entry = _read_token_entry(svr)
    return entry[0] if entry else None


def _read_token_entry(svr: str = "prod") -> Optional[Tuple[str, datetime]]:
    """(토큰, 만료시각) - 만료 _TOKEN_MARGIN 이내인 토큰은 쓰지 않는다. 없으면 None"""
    for path in (token_path(svr), token_path(svr).rsplit("-", 1)[0]):
        entry = _read_token_file(path, svr)
        if entry:
            return entry
    return None


def _read_token_file(path: str, svr: str) -> Optional[Tuple[str, datetime]]:
    """토큰 파일 하나를 읽어 (토큰, 만료시각). 없음·깨짐·다른 서버용·곧 만료면 None (예외 없음)"""
    if not os.path.exists(path):
        return None
    try:
        # 토큰이 저장된 파일 읽기
        with open(path, encoding="UTF-8") as f:
            tkg_tmp = yaml.load(f, Loader=yaml.FullLoader)

        if not tkg_tmp or "token" not in tkg_tmp or "valid-date" not in tkg_tmp:
            return None
        # 다른 서버(실전↔모의)용으로 발급된 토큰은 재사용하지 않음
        if tkg_tmp.get("svr", "prod") != svr:
            return None

        # 토큰 만료 일,시간 (yaml 이 datetime 으로 파싱하지 못한 경우 문자열 → datetime)
        exp_dt = tkg_tmp["valid-date"]
        if not isinstance(exp_dt, datetime):
            exp_dt = datetime.strptime(str(exp_dt), "%Y-%m-%d %H:%M:%S")

        # 저장된 토큰 만료일자 체크 (곧 만료될 토큰은 재사용하지 않음)
        if exp_dt - _TOKEN_MARGIN > datetime.now():
            return tkg_tmp["token"], exp_dt
        return None
    except Exception as e:  # 깨진 파일 등 - 재발급으로 넘어가되 이유를 남긴다
        logging.warning("토큰 파일을 읽지 못해 새로 발급합니다 (%s): %s: %s", os.path.basename(path), type(e).__name__, e)
        return None


# 토큰 유효시간 체크해서 만료된 토큰이면 재발급처리
def _getBaseHeader() -> Dict[str, str]:
    """REST 기본 헤더 사본. auth() 이후에는 먼저 토큰 만료 여부를 보고 필요하면 재발급한다."""
    if _autoReAuth:
        reAuth()
    return copy.deepcopy(_base_headers)


# 가져오기 : 앱키, 앱시크리트, 종합계좌번호(계좌번호 중 숫자8자리), 계좌상품코드(계좌번호 중 숫자2자리), 토큰, 도메인
def _setTRENV(cfg: Dict[str, Any]) -> None:
    """cfg(my_app·my_sec·my_acct·my_prod·my_htsid·my_token·my_url·my_url_ws)로 전역 _TRENV(KISEnv) 설정"""
    nt1 = namedtuple(
        "KISEnv",
        ["my_app", "my_sec", "my_acct", "my_prod", "my_htsid", "my_token", "my_url", "my_url_ws"],
    )
    d = {
        "my_app": cfg["my_app"],  # 앱키
        "my_sec": cfg["my_sec"],  # 앱시크리트
        "my_acct": cfg["my_acct"],  # 종합계좌번호(8자리)
        "my_prod": cfg["my_prod"],  # 계좌상품코드(2자리)
        "my_htsid": cfg["my_htsid"],  # HTS ID
        "my_token": cfg["my_token"],  # 토큰
        "my_url": cfg[
            "my_url"
        ],  # 실전 도메인 (https://openapi.koreainvestment.com:9443)
        "my_url_ws": cfg["my_url_ws"],
    }  # 모의 도메인 (https://openapivts.koreainvestment.com:29443)

    # print(cfg['my_app'])
    global _TRENV
    _TRENV = nt1(**d)


def isPaperTrading() -> bool:  # 모의투자 매매
    """마지막 환경 설정(changeTREnv)이 모의투자(vps)면 True"""
    return _isPaper


# 실전투자면 'prod', 모의투자면 'vps'를 셋팅 하시기 바랍니다.
def changeTREnv(token_key: Optional[str], svr: str = "prod", product: str = _cfg["my_prod"]) -> None:
    """서버·계좌상품에 맞춰 호출 환경(_TRENV)·모의 여부·호출 최소 간격을 바꾼다.

    Args:
        token_key: 쓸 토큰. None/빈 값이면 기존 _TRENV 의 토큰을 유지한다 (auth_ws 가 None 으로 호출).
        svr: 'prod'(실전) 또는 'vps'(모의). rate limit 간격(_smartSleep)도 이 값으로 정해진다.
        product: 계좌상품코드 2자리 (01 주식, 03/08 선물옵션 등). 기본은 yaml 의 my_prod.

    Raises:
        ValueError: svr 이 prod/vps 가 아닐 때.
        KeyError: product 에 맞는 계좌번호 키가 kis_devlp.yaml 에 없을 때 (예: my_acct_future).
    """
    cfg = dict()

    global _isPaper, _smartSleep
    ak1, ak2 = _svr_keys(svr)  # 실전: my_app/my_sec, 모의: paper_app/paper_sec
    _isPaper = svr == "vps"
    _smartSleep = _MIN_INTERVAL[svr]

    cfg["my_app"] = _cfg[ak1]
    cfg["my_sec"] = _cfg[ak2]

    # 계좌번호(앞 8자리) 선택: 상품코드별로 yaml 키가 다름
    #   prod: 01/22/29 → my_acct_stock, 03/08 → my_acct_future
    #   vps : 01 → my_paper_stock, 03 → my_paper_future
    if svr == "prod":
        acct_key = "my_acct_future" if product in ("03", "08") else "my_acct_stock"
    else:
        acct_key = "my_paper_future" if product == "03" else "my_paper_stock"
    if acct_key not in _cfg:
        raise KeyError(
            f"kis_devlp.yaml 에 '{acct_key}' 키가 없습니다 (svr={svr}, product={product})"
        )
    cfg["my_acct"] = _cfg[acct_key]

    cfg["my_prod"] = product
    cfg["my_htsid"] = _cfg["my_htsid"]
    cfg["my_url"] = _cfg[svr]

    # token_key 가 주어지면 그 값을, 아니면 기존 토큰을 유지
    try:
        prev_token = _TRENV.my_token
    except AttributeError:
        prev_token = ""
    cfg["my_token"] = token_key if token_key else prev_token
    cfg["my_url_ws"] = _cfg["ops" if svr == "prod" else "vops"]

    # print(cfg)
    _setTRENV(cfg)


def _getResultObject(json_data: Dict[str, Any]) -> Any:
    """응답 JSON(dict)을 키를 속성으로 쓰는 namedtuple 로 변환"""
    _tc_ = namedtuple("res", json_data.keys())

    return _tc_(**json_data)


# Token 발급, 유효기간 1일, 6시간 이내 발급시 기존 token값 유지, 발급시 알림톡 무조건 발송
# 모의투자인 경우  svr='vps', 투자계좌(01)이 아닌경우 product='XX' 변경하세요 (계좌번호 뒤 2자리)
def auth(svr: str = "prod", product: str = _cfg["my_prod"], url: Optional[str] = None, force: bool = False) -> bool:
    """토큰 발급(또는 저장된 토큰 재사용) 후 환경 설정. 실패 시 False (예외를 올리지 않음)

    _auth_lock 으로 직렬화한다 - 대시보드·봇·틱 스레드가 동시에 발급하면 KIS 의 1분 1회 발급
    제한에 걸리기 때문. 새로 발급하면 KIS 알림톡이 발송된다. 성공하면 _autoReAuth 가 켜져 이후
    REST 호출이 만료 전 자동 재발급한다.

    Args:
        svr: 'prod'(실전) 또는 'vps'(모의). 그 외 값은 False.
        product: 계좌상품코드 2자리. 기본은 yaml 의 my_prod.
        url: 사용하지 않음 (샘플 호환용 인자).
        force: True 면 저장된 토큰을 쓰지 않고 새로 발급한다 (KIS 가 토큰 만료·무효를 알렸을 때).

    Returns:
        성공 True, 실패(네트워크·HTTP 오류·응답 형식 오류·설정 누락·잘못된 svr) False.
    """
    global _last_auth_failure
    with _auth_lock:
        _last_auth_failure = None
        try:
            return _auth(svr, product, force)
        except Exception as e:  # 응답 형식 오류·설정 누락 등
            logging.error("KIS 인증 실패 (%s): %s: %s", svr, type(e).__name__, e)
            _last_auth_failure = {"kind": "error", "transient": False, "detail": f"{type(e).__name__}: {e}"}
            return False


def auth_failure() -> Optional[Dict[str, Any]]:
    """마지막 auth() 실패 원인. 성공했거나 아직 부르지 않았으면 None.

    Returns:
        ``{"kind", "transient", "detail"}`` - kind 는 "network"(요청이 KIS 에 닿지 않음 - 인터넷·DNS),
        "http"(KIS 가 거부), "error"(응답 형식·설정 누락). transient 는 잠시 뒤 다시 시도할 만한지
        (네트워크, HTTP 5xx, 발급 1분 1회 제한 EGW00133). 앱키·시크릿 거부(그 밖의 4xx)는 False.
    """
    return _last_auth_failure


def _auth(svr: str, product: str, force: bool = False) -> bool:
    """auth() 본체 (잠금은 호출부가 잡는다). 유효한 저장 토큰이 있으면 재사용, 없거나 force 면 tokenP 발급.

    Args:
        svr: 'prod' 또는 'vps'.
        product: 계좌상품코드 2자리.
        force: 저장된 토큰을 쓰지 않는다 (예전엔 강제 재발급도 파일의 같은 토큰을 다시 써서, KIS 가 무효로 본 토큰이면
            파일 만료 시각까지 모든 요청이 두 번씩 실패했다).

    Returns:
        성공 True, 발급 요청 실패·HTTP 오류 False.

    Raises:
        ValueError: svr 이 prod/vps 가 아닐 때. 응답 형식 오류 등 기타 예외도 그대로 올라가며
            auth() 가 잡아 False 로 바꾼다.
        KeyError: 설정 키 누락 (changeTREnv 참고).
    """
    global _token_expiry, _last_auth_failure
    p = {
        "grant_type": "client_credentials",
    }
    # 개인 환경파일 "kis_devlp.yaml" 파일을 참조하여 앱키, 앱시크리트 정보 가져오기
    # 개인 환경파일명과 위치는 고객님만 아는 위치로 설정 바랍니다.
    ak1, ak2 = _svr_keys(svr)

    # 앱키, 앱시크리트 가져오기
    p["appkey"] = _cfg[ak1]
    p["appsecret"] = _cfg[ak2]

    # 기존 발급된 토큰이 있는지 확인
    saved = None if force else _read_token_entry(svr)  # 기존 발급 토큰 확인 (같은 서버용만 재사용)
    if saved is None:  # 기존 발급 토큰 확인이 안되면 발급처리
        url = f"{_cfg[svr]}/oauth2/tokenP"
        try:
            res = requests.post(
                url,
                data=json.dumps(p),
                headers=copy.deepcopy(_base_headers),
                timeout=_AUTH_TIMEOUT,
            )  # 토큰 발급
        except requests.RequestException as e:
            logging.error("KIS 토큰 발급 실패 (%s): %s: %s", svr, type(e).__name__, e)
            _last_auth_failure = {"kind": "network", "transient": True,
                                  "detail": f"{type(e).__name__} ({_failure_cause(e)})"}
            return False
        rescode = res.status_code
        if rescode == 200:  # 토큰 정상 발급
            my_token = _getResultObject(res.json()).access_token  # 토큰값 가져오기
            my_expired = _getResultObject(
                res.json()
            ).access_token_token_expired  # 토큰값 만료일시 가져오기
            try:  # 저장 실패(폴더 잠김 등)로 방금 받은 토큰을 버리면 재발급·알림톡이 반복된다
                save_token(my_token, my_expired, svr)
            except OSError as e:
                logging.error("토큰 파일 저장 실패 - 이번 실행 동안만 메모리의 토큰을 씁니다: %s", e)
            _token_expiry = datetime.strptime(my_expired, "%Y-%m-%d %H:%M:%S")
        else:
            logging.error("KIS 토큰 발급 실패 (%s) HTTP %s | %s", svr, rescode, res.text[:300])
            code = next((c for c in _AUTH_TRANSIENT_CODES if c in res.text), None)
            _last_auth_failure = {"kind": "http", "transient": rescode >= 500 or code is not None,
                                  "detail": f"HTTP {rescode}" + (f" {code}" if code else "")}
            return False
    else:
        my_token, _token_expiry = saved  # 기존 발급 토큰 확인되어 기존 토큰 사용

    # 발급토큰 정보 포함해서 헤더값 저장 관리, API 호출시 필요
    changeTREnv(my_token, svr, product)

    _base_headers["authorization"] = f"Bearer {my_token}"
    _base_headers["appkey"] = _TRENV.my_app
    _base_headers["appsecret"] = _TRENV.my_sec

    global _last_auth_time, _last_auth_svr, _last_auth_product, _autoReAuth
    _last_auth_time = datetime.now()
    _last_auth_svr = svr
    _last_auth_product = product
    _autoReAuth = True  # 이후 API 호출 시 토큰 만료(1일) 자동 재발급

    if _DEBUG:
        print(f"[{_last_auth_time}] => get AUTH Key completed!")
    return True


# end of initialize, 토큰 재발급, 토큰 발급시 유효시간 1일
# 프로그램 실행시 _last_auth_time에 저장하여 유효시간 체크, 유효시간 만료시 토큰 발급 처리
def _token_stale(now: datetime) -> bool:
    """재발급이 필요한지. 실제 만료 시각을 알면 만료 _TOKEN_MARGIN 전부터 True,
    모르면(구 경로) 마지막 auth() 후 24시간 기준."""
    if _token_expiry is not None:
        return now >= _token_expiry - _TOKEN_MARGIN
    return (now - _last_auth_time).total_seconds() >= 86400  # 유효시간 1일


def reAuth(svr: Optional[str] = None, product: Optional[str] = None, force: bool = False) -> None:
    """마지막 auth() 와 같은 환경으로, 토큰이 곧 만료되면(또는 force) 재발급.
    여러 스레드가 동시에 불러도 발급은 한 번만 하고, 실패하면 _AUTH_RETRY_SEC 동안 다시 시도하지 않는다.

    잠금 밖에서 한 번, 안에서 한 번 만료를 확인한다 (double-checked) - 대기하던 스레드가 방금 다른
    스레드가 받은 토큰을 또 발급하지 않도록. 실패해도 예외를 올리지 않고 로그만 남긴다.

    Args:
        svr: 'prod'/'vps'. None 이면 마지막 auth() 의 서버.
        product: 계좌상품코드. None 이면 마지막 auth() 의 값.
        force: True 면 만료 여부와 관계없이 재발급 (토큰 만료 응답을 받았을 때). 단 실패 후
            _AUTH_RETRY_SEC 이내면 force 여도 시도하지 않는다.
    """
    global _next_auth_attempt
    if not force and not _token_stale(datetime.now()):
        return
    with _auth_lock:
        if not force and not _token_stale(datetime.now()):  # 다른 스레드가 방금 재발급함
            return
        if time.monotonic() < _next_auth_attempt:
            return
        svr, product = svr or _last_auth_svr, product or _last_auth_product
        if not (auth(svr, product, force=True) if force else auth(svr, product)):
            _next_auth_attempt = time.monotonic() + _AUTH_RETRY_SEC
            logging.error("KIS 토큰 재발급 실패 - %.0f초 후 다시 시도", _AUTH_RETRY_SEC)


def getEnv() -> Dict[str, Any]:
    """kis_devlp.yaml 설정 dict (비밀값 포함 - 출력 금지)"""
    return _cfg


def smart_sleep() -> None:
    """현재 서버의 호출 최소 간격(_smartSleep)만큼 대기 (웹소켓 샘플용, REST 는 _url_fetch 가 자체 대기)"""
    if _DEBUG:
        print(f"[RateLimit] Sleeping {_smartSleep}s ")

    time.sleep(_smartSleep)


def getTREnv() -> Any:
    """현재 호출 환경 KISEnv namedtuple (my_app, my_sec, my_acct, my_prod, my_htsid, my_token,
    my_url, my_url_ws). auth()/changeTREnv() 전에는 빈 tuple 이다."""
    return _TRENV


# 주문 API에서 사용할 hash key값을 받아 header에 설정해 주는 함수
# 현재는 hash key 필수 사항아님, 생략가능, API 호출과정에서 변조 우려를 하는 경우 사용
# Input: HTTP Header, HTTP post param
# Output: None
def set_order_hash_key(h: Dict[str, Any], p: Dict[str, Any]) -> None:
    """주문 본문 p 의 hashkey 를 발급받아 헤더 h 에 넣는다 (h 를 직접 수정).

    봇에서는 사용하지 않음(샘플 호환) - hashkey 는 선택 사항이고 rate limiter 를 거치지 않는다.
    실패하면 로그만 남기고 h 를 그대로 둔다. 네트워크 예외는 그대로 올라간다.

    Args:
        h: 요청 헤더 dict.
        p: 주문 요청 본문 dict.
    """
    url = f"{getTREnv().my_url}/uapi/hashkey"  # hashkey 발급 API URL

    res = requests.post(url, data=json.dumps(p), headers=h, timeout=_REQUEST_TIMEOUT)
    rescode = res.status_code
    if rescode == 200:
        h["hashkey"] = _getResultObject(res.json()).HASH
    else:
        logging.error("KIS hashkey 발급 실패 HTTP %s", rescode)


# API 호출 응답에 필요한 처리 공통 함수
class APIResp:
    """HTTP 200 응답 래퍼. 소문자 헤더와 JSON 본문을 namedtuple 로 보관한다.

    rt_cd == "0" 이면 isOK(). 오류 코드·메시지는 본문의 msg_cd/msg1.
    """

    def __init__(self, resp: requests.Response) -> None:
        """응답을 파싱해 보관한다.

        Args:
            resp: requests 응답 (테스트에서는 같은 속성을 가진 가짜 객체).

        Raises:
            ValueError: 본문이 JSON 이 아니거나 JSON 객체(dict)가 아닐 때.
            TypeError: 본문 키가 namedtuple 필드로 쓸 수 없을 때 등.
        """
        self._rescode = resp.status_code
        self._resp = resp
        self._header = self._setHeader()
        self._body = self._setBody()
        self._err_code = getattr(self._body, "msg_cd", "")
        self._err_message = getattr(self._body, "msg1", "")

    def getResCode(self) -> int:
        """HTTP 상태 코드"""
        return self._rescode

    def _setHeader(self) -> Any:
        """소문자 이름의 응답 헤더(tr_id, tr_cont 등 KIS 헤더)만 모은 namedtuple"""
        fld = dict()
        for x in self._resp.headers.keys():
            if x.islower():
                fld[x] = self._resp.headers.get(x)
        _th_ = namedtuple("header", fld.keys())

        return _th_(**fld)

    def _setBody(self) -> Any:
        """JSON 본문 namedtuple. 객체가 아니면 ValueError"""
        data = self._resp.json()
        if not isinstance(data, dict):  # 배열 등 - 호출부에서 파싱 실패로 처리
            raise ValueError(f"응답 본문이 JSON 객체가 아님: {type(data).__name__}")
        _tb_ = namedtuple("body", data.keys())

        return _tb_(**data)

    def getHeader(self) -> Any:
        """응답 헤더 namedtuple (연속조회 여부 tr_cont 등)"""
        return self._header

    def getBody(self) -> Any:
        """응답 본문 namedtuple (rt_cd, msg_cd, msg1, output 등)"""
        return self._body

    def getResponse(self) -> requests.Response:
        """원본 requests 응답"""
        return self._resp

    def isOK(self) -> bool:
        """KIS 처리 성공(rt_cd == "0") 여부. HTTP 200 이어도 업무 오류면 False"""
        return getattr(self.getBody(), "rt_cd", None) == "0"

    def getErrorCode(self) -> str:
        """KIS 메시지 코드 msg_cd (없으면 빈 문자열)"""
        return self._err_code

    def getErrorMessage(self) -> str:
        """KIS 메시지 msg1 (없으면 빈 문자열)"""
        return self._err_message

    def printAll(self) -> None:
        """헤더·본문 전체를 stdout 에 출력 (디버그용)"""
        print("<Header>")
        for x in self.getHeader()._fields:
            print(f"\t-{x}: {getattr(self.getHeader(), x)}")
        print("<Body>")
        for x in self.getBody()._fields:
            print(f"\t-{x}: {getattr(self.getBody(), x)}")

    def printError(self, url: str) -> None:
        """오류 요약(HTTP 코드·rt_cd·msg_cd·msg1)을 stdout 에 출력 (샘플 호환, 봇은 logging 사용)"""
        print(
            "-------------------------------\nError in response: ",
            self.getResCode(),
            " url=",
            url,
        )
        print(
            "rt_cd : ",
            self.getBody().rt_cd,
            "/ msg_cd : ",
            self.getErrorCode(),
            "/ msg1 : ",
            self.getErrorMessage(),
        )
        print("-------------------------------")

    # end of class APIResp


class APIRespError(APIResp):
    """실패 응답 래퍼. _url_fetch 가 예외 대신 돌려준다 (isOK() 는 항상 False).

    네트워크 예외는 status_code 0, HTTP 오류·비JSON 응답은 해당 상태 코드. 본문/헤더 접근은
    빈 객체를 돌려줘 호출부가 AttributeError 없이 실패 처리할 수 있게 한다.
    `sent` 는 요청이 서버에 닿았는지: True(응답을 받음 - 거부면 처리 안 됨), False(연결 단계에서 실패 - 확실히
    안 나감), None(응답을 기다리다 끊김 - 주문이면 접수됐을 수 있다).
    """

    def __init__(self, status_code: int, error_text: str, sent: Optional[bool] = True) -> None:
        """오류 정보를 보관한다.

        Args:
            status_code: HTTP 상태 코드 (요청 자체가 실패하면 0).
            error_text: 응답 본문 또는 예외 메시지. KIS 오류 JSON(msg_cd/msg1)이면 그 값을
                오류 코드·메시지로 쓴다 - HTTP 500 에도 잔고 부족·EGW00201 같은 코드가 온다.
            sent: 서버에 닿았는지 (True/False/None=모름, `_request_maybe_sent`).
        """
        # 부모 생성자 호출하지 않고 직접 초기화
        self.status_code = status_code
        self.error_text = error_text
        self.sent = sent
        self._error_code = str(status_code)
        self._error_message = error_text
        try:  # KIS 는 HTTP 500 본문에도 msg_cd/msg1 을 준다 (예: 잔고 부족)
            j = json.loads(error_text) if error_text else None
            if isinstance(j, dict) and j.get("msg_cd"):
                self._error_code = str(j["msg_cd"])
                self._error_message = str(j.get("msg1") or error_text)
        except (ValueError, TypeError):
            pass

    def isOK(self) -> bool:
        """항상 False"""
        return False

    def getErrorCode(self) -> str:
        """KIS msg_cd, 없으면 HTTP 상태 코드 문자열"""
        return self._error_code

    def getErrorMessage(self) -> str:
        """KIS msg1, 없으면 원문 오류 텍스트"""
        return self._error_message

    def getBody(self) -> Any:
        """모든 속성이 None 인 빈 본문 객체"""
        # 빈 객체 리턴 (속성 접근 시 AttributeError 방지)
        class EmptyBody:
            """모든 속성 접근에 None 을 돌려주는 빈 본문"""

            def __getattr__(self, name: str) -> None:
                """없는 속성은 None"""
                return None

        return EmptyBody()

    def getHeader(self) -> Any:
        """모든 속성이 빈 문자열인 빈 헤더 객체 (tr_cont == "" 이라 연속조회가 멈춘다)"""
        # 빈 객체 리턴
        class EmptyHeader:
            """모든 속성 접근에 빈 문자열을 돌려주는 빈 헤더"""

            tr_cont = ""

            def __getattr__(self, name: str) -> str:
                """없는 속성은 빈 문자열"""
                return ""

        return EmptyHeader()

    def printAll(self) -> None:
        """상태 코드·오류 원문을 stdout 에 출력 (디버그용)"""
        print("=== ERROR RESPONSE ===")
        print(f"Status Code: {self.status_code}")
        print(f"Error Message: {self.error_text}")
        print("======================")

    def printError(self, url: str = "") -> None:
        """상태 코드·오류 원문(과 url)을 stdout 에 출력"""
        print(f"Error Code : {self.status_code} | {self.error_text}")
        if url:
            print(f"URL: {url}")


########### API call wrapping : API 호출 공통


def _request_maybe_sent(e: requests.RequestException) -> Optional[bool]:
    """네트워크 오류가 난 요청이 서버에 닿았을 수 있는지.

    연결 타임아웃·이름 풀이(DNS)·연결 거부는 요청을 보내기 전 단계라 False(확실히 안 나감). 응답 대기 중
    타임아웃·연결 끊김·응답 일부만 받음은 None(모름 - 주문이면 접수됐을 수 있어 호출부가 잔고로 확인).
    애매하면 None 으로 둔다 (안 나간 주문을 나갔을 수 있다고 보는 쪽이 안전하다).

    Args:
        e: requests 예외.

    Returns:
        False 또는 None.
    """
    if isinstance(e, (requests.exceptions.ConnectTimeout, requests.exceptions.ProxyError)):
        return False
    if isinstance(e, requests.exceptions.ConnectionError) and not isinstance(e, requests.exceptions.SSLError) and e.args:
        reason = getattr(e.args[0], "reason", None)  # urllib3 MaxRetryError(reason=...)
        if isinstance(reason, (urllib3.exceptions.NewConnectionError, urllib3.exceptions.ConnectTimeoutError)):
            return False  # NameResolutionError(DNS) 도 NewConnectionError 다
    return None


def _failure_cause(e: requests.RequestException) -> str:
    """네트워크 오류의 원인 이름 (로그·연결 상태 표시용): dns / refused / connect_timeout / read_timeout / ssl / reset / other.

    dns(getaddrinfo 실패)는 대개 PC 쪽 문제다 - 2026-10-12~15 실전 실패의 95% 가 노트북 대기(모던 스탠바이) 뒤 DNS 였다.
    """
    if isinstance(e, requests.exceptions.ConnectTimeout):
        return "connect_timeout"
    if isinstance(e, requests.exceptions.ReadTimeout):
        return "read_timeout"
    if isinstance(e, requests.exceptions.SSLError):
        return "ssl"
    if isinstance(e, requests.exceptions.ConnectionError):
        reason = getattr(e.args[0], "reason", None) if e.args else None
        if isinstance(reason, urllib3.exceptions.NameResolutionError):
            return "dns"
        if isinstance(reason, urllib3.exceptions.NewConnectionError):
            return "refused"
        if isinstance(reason, urllib3.exceptions.ConnectTimeoutError):
            return "connect_timeout"
        return "reset"
    return "other"


NET_DOWN_FAILS = 3  # 네트워크 실패가 이만큼 이어지면 '연결 끊김'
NET_SUMMARY_SEC = 60.0  # 끊긴 동안 실패를 한 줄씩 남기지 않고 이 간격으로 요약


class _NetState:
    """KIS 연결 상태 (모든 요청 공용, 스레드 안전).

    네트워크 실패(응답 없음)가 NET_DOWN_FAILS 번 이어지면 '끊김'으로 보고, 그 뒤 실패는 (경로·예외·원인)별로 세어
    NET_SUMMARY_SEC 마다 ``KIS 요청 실패 <경로> | <예외> ×N (<원인>, 최근 S초)`` 로 요약한다 - 10/15 처럼 9종목이 초당
    한 번씩 실패하면 실패 하나에 두 줄이 4곳에 쓰여 하루 수십 MB 가 되고 화면 로그가 1분 안에 덮였다. 응답이 하나라도
    오면(HTTP 오류 포함) 복구로 보고 끊긴 시간·실패 수를 한 줄 남긴다. 로그 문구는 runtime/log_analysis.py 정규식과
    맞물린다(바꾸면 함께 고칠 것).
    """

    def __init__(self) -> None:
        """끊기지 않은 상태로 시작한다."""
        self._lock = threading.Lock()
        self._clock: Callable[[], float] = time.monotonic  # 테스트가 바꾼다 (요약 간격 계산용)
        self.fails = 0  # 연속 네트워크 실패 수
        self.down_since: Optional[float] = None
        self.down_wall: Optional[str] = None
        self.window_start = 0.0
        self.counts: Counter = Counter()
        self.cause: Optional[str] = None
        self.last_error = ""

    def failure(self, api_url: str, e: requests.RequestException) -> None:
        """네트워크 실패 1건 기록 (끊기기 전에는 한 줄씩 자세히, 끊긴 뒤에는 세어서 요약).

        Args:
            api_url: 요청 경로.
            e: requests 예외 (문구의 계좌번호는 가린다).
        """
        name, cause, msg = type(e).__name__, _failure_cause(e), _mask_account(str(e))
        lines: List[Tuple[int, str]] = []
        with self._lock:
            self.fails += 1
            self.cause, self.last_error = cause, f"{name}: {msg}"[:300]
            now = self._clock()
            if self.down_since is None:
                lines.append((logging.ERROR, f"KIS 요청 실패 {api_url} | {name} ({cause}): {msg}"))
                if self.fails >= NET_DOWN_FAILS:
                    self.down_since = self.window_start = now
                    self.down_wall = datetime.now().isoformat(timespec="seconds")
                    lines.append((logging.ERROR, f"KIS 연결 끊김 (원인 {cause}, 연속 {self.fails}회) - 이후 요청 실패는 "
                                                 f"{NET_SUMMARY_SEC:.0f}초마다 요약합니다"))
            else:
                self.counts[(api_url, name, cause)] += 1
                if now - self.window_start >= NET_SUMMARY_SEC:
                    lines += self._summary_locked(now)
        for level, line in lines:
            logging.log(level, line)

    def _summary_locked(self, now: float) -> List[Tuple[int, str]]:
        """모아 둔 실패 수를 요약 줄로 만들고 비운다 (잠금은 호출부가 쥔다)."""
        secs = now - self.window_start
        out = [(logging.WARNING, f"KIS 요청 실패 {url} | {name} ×{n} ({cause}, 최근 {secs:.0f}초)")
               for (url, name, cause), n in sorted(self.counts.items())]
        self.counts.clear()
        self.window_start = now
        return out

    def success(self) -> None:
        """응답을 받았다 (HTTP 오류 포함). 끊겨 있었으면 남은 요약과 복구 한 줄을 남긴다."""
        lines: List[Tuple[int, str]] = []
        with self._lock:
            if self.fails == 0:
                return
            if self.down_since is not None:
                now = self._clock()
                lines += self._summary_locked(now)
                dur = now - self.down_since
                lines.append((logging.WARNING, f"KIS 연결 복구 - 끊김 {int(dur // 60)}분 {int(dur % 60)}초, "
                                               f"실패 {self.fails}건"))
            self.fails, self.down_since, self.down_wall, self.cause = 0, None, None, None
            self.counts.clear()
        for level, line in lines:
            logging.log(level, line)

    def status(self) -> Dict[str, Any]:
        """연결 상태 사본 (대시보드·세션 루프용)."""
        with self._lock:
            return {"down": self.down_since is not None, "since": self.down_wall, "cause": self.cause,
                    "fails": self.fails, "last_error": self.last_error}


_net = _NetState()


def net_status() -> Dict[str, Any]:
    """KIS 연결 상태: ``{down, since(끊긴 시각 ISO), cause(dns 등), fails(연속 실패), last_error}``."""
    return _net.status()


def _ledger_trace(prior: List[Tuple[float, str]], sent_at: float, own_prev_sent: Optional[float]) -> str:
    """EGW00215 경고 끝에 붙일 직전 원장 호출 문구.

    Args:
        prior: 이 시도 전의 원장 호출 (보낸 시각, 경로), 오래된 것부터.
        sent_at: 거부된 시도를 보낸 시각 (monotonic).
        own_prev_sent: 같은 요청의 직전 시도를 보낸 시각 (첫 시도면 None).

    Returns:
        ``" | 직전 원장 호출 inquire-balance 0.42초 전 (3초 안 2건)"`` 꼴, 기록이 없으면 ``" | 직전 원장 호출 없음"``.
    """
    if not prior:
        return " | 직전 원장 호출 없음"
    at, path = prior[-1]
    name = path.rsplit("/", 1)[-1] + ("(이 요청 이전 시도)" if at == own_prev_sent else "")
    recent = sum(1 for t, _ in prior if sent_at - t <= _LEDGER_TRACE_SEC)
    return f" | 직전 원장 호출 {name} {sent_at - at:.2f}초 전 ({_LEDGER_TRACE_SEC:g}초 안 {recent}건)"


def _log_if_slow(api_url: str, queued_sec: float, http_sec: float) -> None:
    """요청이 _SLOW_REQUEST_SEC 넘게 걸렸으면 어디서 걸렸는지 경고로 남긴다 (3초 넘는 틱 공백의 원인 구분용).

    Args:
        api_url: API 경로.
        queued_sec: 호출 간격 잠금을 기다린 시간(초) - 앞선 호출·재시도 백오프에 밀린 우리 쪽 몫.
        http_sec: 보내고 응답을 받기까지 걸린 시간(초) - KIS·네트워크 쪽 몫 (PC 가 멈춰도 늘어난다).
    """
    if max(queued_sec, http_sec) >= _SLOW_REQUEST_SEC:
        logging.warning("KIS 요청 지연 %s | 응답 %.1f초 · 순서 대기 %.1f초", api_url, http_sec, queued_sec)


def _url_fetch(
        api_url: str,
        ptr_id: str,
        tr_cont: str,
        params: Dict[str, Any],
        appendHeaders: Optional[Dict[str, Any]] = None,
        postFlag: bool = False,
        hashFlag: bool = True,
        rate_retries: Optional[int] = None,
        rate_backoff: float = 1.0,
) -> APIResp:
    """KIS REST API 공통 호출. 모든 REST 호출은 이 함수를 지난다.

    - 모의투자로 인증된 상태면 TR_ID 첫 글자 T/J/C 를 V 로 바꾼다 (KIS 는 실전·모의 TR_ID 가
      첫 글자만 다름). 그래도 호출부는 data_fetcher.is_real_env() 로 TR_ID 를 명시한다.
    - rate limit: 서버별 최소 간격(_smartSleep, 기본 실전 0.05s·모의 0.5s)을 _rate_lock 으로 스레드 간
      직렬화한다. KIS 는 간격이 한도와 딱 맞으면 네트워크 지연 흔들림만으로 거부한다(2026-10-19 실측:
      모의는 초당 약 2건처럼 동작) - 거부가 잦으면 .env KIS_MIN_INTERVAL_REAL/DEMO 로 여유를 둔다.
    - 초당 한도 거부는 처리 전 거부라 백오프(rate_backoff × 1, 2, ...) 후 최대 rate_retries 회 재시도한다.
      조회는 EGW00201·EGW00215, 주문(POST)은 게이트웨이 거부가 확실한 EGW00201 만.
      백오프 중에는 잠금을 잡지 않고 다음 호출 가능 시각만 미뤄 다른 스레드도 함께 늦춘다.
    - 토큰 만료 응답(EGW00123/EGW00121)이면 한 번만 강제 재발급 후 재시도한다.
    - 타임아웃·연결 오류는 재시도하지 않는다 (주문이 실제로 접수됐을 수 있어 중복 주문 위험).

    실패 로그 문구("KIS 요청 실패 …", "KIS HTTP …", "EGW00201")는 runtime/log_analysis.py 정규식과
    맞물려 있으므로 바꾸면 그쪽도 함께 고친다.

    Args:
        api_url: 도메인 뒤 경로 (예: '/uapi/domestic-stock/v1/trading/order-cash').
        ptr_id: 실전 기준 TR_ID (예: 'TTTC0802U'). 모의면 자동 V 치환.
        tr_cont: 연속조회 헤더 ('' 최초, 'N' 다음 페이지).
        params: GET 이면 쿼리 파라미터, POST 면 JSON 본문.
        appendHeaders: 추가·덮어쓸 헤더.
        postFlag: True 면 POST(주문 등), False 면 GET.
        hashFlag: 사용하지 않음 (hashkey 설정은 주석 처리됨, 샘플 호환 인자).
        rate_retries: 초당 한도 거부 재시도 횟수. None 이면 _RATE_LIMIT_RETRIES. 1초 주기 호가 폴링처럼
            다음 조회가 곧 대신하는 호출은 줄인다 (긴 재시도는 그 종목을 몇 초 멈추고 호출을 몰리게 한다).
        rate_backoff: 재시도 백오프 단위(초). n 번째 재시도 전 rate_backoff × n 만큼 모든 호출을 늦춘다.

    Returns:
        성공(HTTP 200·JSON 객체)이면 APIResp - 업무 성공 여부는 isOK() 로 본다.
        네트워크 예외(status 0)·HTTP 오류·파싱 실패면 APIRespError (예외를 올리지 않음).
    """
    url = f"{getTREnv().my_url}{api_url}"

    headers = _getBaseHeader()  # 기본 header 값 정리

    # 추가 Header 설정
    tr_id = ptr_id
    if ptr_id[0] in ("T", "J", "C"):  # 실전투자용 TR id 체크
        if isPaperTrading():  # 모의투자용 TR id 식별
            tr_id = "V" + ptr_id[1:]

    headers["tr_id"] = tr_id  # 트랜젝션 TR id
    headers["custtype"] = "P"  # 일반(개인고객,법인고객) "P", 제휴사 "B"
    headers["tr_cont"] = tr_cont  # 트랜젝션 TR id

    if appendHeaders is not None:
        if len(appendHeaders) > 0:
            for x in appendHeaders.keys():
                headers[x] = appendHeaders.get(x)

    if _DEBUG:
        print("< Sending Info >")
        print(f"URL: {url}, TR: {tr_id}")
        print(f"<header>\n{_masked(headers)}")
        print(f"<body>\n{params}")

    global _last_api_call_time, _ledger_next_call
    rate_codes = _RATE_LIMIT_CODES_POST if postFlag else _RATE_LIMIT_CODES
    max_rate_retries = _RATE_LIMIT_RETRIES if rate_retries is None else rate_retries
    ledger = api_url.startswith(_LEDGER_PREFIX)
    timeout = (_CONNECT_TIMEOUT, _REQUEST_TIMEOUT)
    reauthed = False
    # 재시도 두 종류를 따로 센다: 초당 호출 초과는 attempt(최대 _RATE_LIMIT_RETRIES), 토큰 만료는 reauthed(한 번).
    # 예전엔 같은 for 카운터를 써서 토큰 재발급이 초과 재시도 한 번을 먹었고, 재시도 0 이면 재발급 뒤 다시 보내지 않았다.
    attempt = 0
    prior_ledger: List[Tuple[float, str]] = []
    own_prev_sent: Optional[float] = None  # 이 요청의 직전 시도를 보낸 시각 (재시도 경고에서 구분)
    while True:
        if ledger:  # 원장 한도(EGW00215) 직후면 계좌 계열 호출만 풀릴 때까지 기다린다 (잠금 밖, 호출 간격 자리를 잡기 전에)
            ledger_wait = _ledger_next_call - time.monotonic()
            if ledger_wait > 0:
                time.sleep(ledger_wait)
        # Rate Limiting: 모의투자 0.5초, 실전 0.05초 최소 간격 보장 (스레드 간 직렬화)
        queued_at = time.monotonic()
        with _rate_lock:
            elapsed = time.monotonic() - _last_api_call_time
            if elapsed < _smartSleep:
                wait_time = _smartSleep - elapsed
                if _DEBUG:
                    print(f"[RateLimit] Waiting {wait_time:.3f}s before API call")
                time.sleep(wait_time)
            _last_api_call_time = sent_at = time.monotonic()
            if ledger:
                prior_ledger = list(_ledger_calls)  # 이 호출 전의 원장 호출 (EGW00215 경고용)
                _ledger_calls.append((sent_at, api_url))

        try:
            if postFlag:
                # if (hashFlag): set_order_hash_key(headers, params)
                res = _http_post(url, headers=headers, data=json.dumps(params), timeout=timeout)
            else:
                res = _http_get(url, headers=headers, params=params, timeout=timeout)
        except requests.RequestException as e:
            # 타임아웃 등은 재시도하지 않는다 (주문이 실제로 접수됐을 수 있음). 끊긴 동안 로그는 _net 이 요약한다
            _net.failure(api_url, e)
            return APIRespError(0, _mask_account(str(e)), sent=_request_maybe_sent(e))
        _net.success()
        _log_if_slow(api_url, sent_at - queued_at, time.monotonic() - sent_at)

        # 초당 호출 초과 거부 → 처리되지 않은 요청이므로 대기 후 재시도
        #   EGW00201: 게이트웨이(앱키) 한도, EGW00215: 원장(계좌) 조회 한도 - 실전에서 잔고 조회 시 발생
        failed = res.status_code != 200
        # 토큰 만료 거부 → 한 번만 재발급 후 재시도 (처리 전 거부라 주문도 안전)
        if failed and not reauthed and _autoReAuth and any(c in res.text for c in _TOKEN_EXPIRED_CODES):
            reauthed = True
            logging.warning("KIS 토큰 만료 응답 %s - 재발급 후 재시도", api_url)
            reAuth(force=True)
            headers["authorization"] = _base_headers.get("authorization", "")
            continue
        rate_code = next((c for c in rate_codes if c in res.text), None) if failed else None
        if rate_code and attempt < max_rate_retries:
            backoff = rate_backoff * (attempt + 1)
            trace = _ledger_trace(prior_ledger, sent_at, own_prev_sent) if rate_code == "EGW00215" and ledger else ""
            logging.warning("KIS 초당 호출 초과(%s) %s - %.1fs 후 재시도 %d/%d%s",
                            rate_code, api_url, backoff, attempt + 1, max_rate_retries, trace)
            own_prev_sent = sent_at
            with _rate_lock:  # 다른 스레드 호출도 함께 늦춘다 (다음 호출 가능 시각을 미룸, 잠금은 잡고 자지 않음)
                if rate_code == "EGW00215":  # 원장(계좌) 한도: 계좌 계열만 늦춘다 (시세 조회는 그대로)
                    _ledger_next_call = max(_ledger_next_call, time.monotonic() + backoff)
                else:  # 게이트웨이(앱키) 한도: 모든 호출을 늦춘다
                    _last_api_call_time = max(_last_api_call_time, time.monotonic() + backoff - _smartSleep)
            time.sleep(backoff)
            attempt += 1
            continue
        break

    if res.status_code == 200:
        try:
            ar = APIResp(res)
        except (ValueError, TypeError) as e:  # JSON 아님 / 필드 형식 오류
            logging.error("KIS 응답 파싱 실패 %s | %s", api_url, e)
            return APIRespError(res.status_code, res.text)
        if _DEBUG:
            ar.printAll()
        return ar
    else:
        logging.error("KIS HTTP %s %s | %s", res.status_code, api_url, _mask_account(res.text[:300]))
        return APIRespError(res.status_code, res.text)


# auth()
# print("Pass through the end of the line")


########### New - websocket 대응

_base_headers_ws = {
    "content-type": "utf-8",
}


def _getBaseHeader_ws() -> Dict[str, str]:
    """웹소켓 기본 헤더 사본 (샘플 호환, 봇에서는 사용하지 않음). auth() 이후면 접속키 만료도 확인"""
    if _autoReAuth:
        reAuth_ws()

    return copy.deepcopy(_base_headers_ws)


def auth_ws(svr: str = "prod", product: str = _cfg["my_prod"]) -> None:
    """웹소켓 접속키(approval_key) 발급 후 웹소켓 헤더·환경 설정.

    봇에서는 사용하지 않음(샘플 호환) - 실시간 시세는 REST 호가 폴링을 쓴다. 발급 실패는 로그만 남기고
    반환한다 (auth() 와 달리 결과를 돌려주지 않는다).

    Args:
        svr: 'prod' 또는 'vps'.
        product: 계좌상품코드 2자리.

    Raises:
        ValueError: svr 이 prod/vps 가 아닐 때.
        requests.RequestException: 네트워크 오류 (잡지 않음).
    """
    p ={"grant_type": "client_credentials"}
    ak1, ak2 = _svr_keys(svr)

    p["appkey"] = _cfg[ak1]
    p["secretkey"] = _cfg[ak2]

    url = f"{_cfg[svr]}/oauth2/Approval"
    res = requests.post(
        url, data=json.dumps(p), headers=copy.deepcopy(_base_headers), timeout=_REQUEST_TIMEOUT
    )  # 접속키 발급
    rescode = res.status_code
    if rescode == 200:  # 토큰 정상 발급
        approval_key = _getResultObject(res.json()).approval_key
    else:
        logging.error("KIS 웹소켓 접속키 발급 실패 (%s) HTTP %s | %s", svr, rescode, res.text[:300])
        return

    changeTREnv(None, svr, product)

    _base_headers_ws["approval_key"] = approval_key

    global _last_auth_ws_time
    _last_auth_ws_time = datetime.now()

    if _DEBUG:
        print(f"[{_last_auth_ws_time}] => get AUTH Key completed!")


def reAuth_ws(svr: str = "prod", product: str = _cfg["my_prod"]) -> None:
    """마지막 접속키 발급 후 24시간이 지났으면 auth_ws() 로 재발급 (샘플 호환, 봇에서는 사용하지 않음)"""
    n2 = datetime.now()
    if (n2 - _last_auth_ws_time).total_seconds() >= 86400:
        auth_ws(svr, product)


def data_fetch(
        tr_id: str, tr_type: str, params: Dict[str, Any], appendHeaders: Optional[Dict[str, Any]] = None
) -> dict:
    """웹소켓 구독 요청 메시지를 만든다 (전송은 하지 않음). 샘플 호환, 봇에서는 사용하지 않음.

    Args:
        tr_id: 실시간 TR_ID.
        tr_type: '1' 구독, '2' 해제.
        params: body.input 에 합칠 값 (보통 tr_key).
        appendHeaders: 추가·덮어쓸 헤더.

    Returns:
        {"header": 헤더 dict, "body": {"input": {"tr_id": ..., **params}}}.
    """
    headers = _getBaseHeader_ws()  # 기본 header 값 정리

    headers["tr_type"] = tr_type
    headers["custtype"] = "P"

    if appendHeaders is not None:
        if len(appendHeaders) > 0:
            for x in appendHeaders.keys():
                headers[x] = appendHeaders.get(x)

    if _DEBUG:
        print("< Sending Info >")
        print(f"TR: {tr_id}")
        print(f"<header>\n{_masked(headers)}")

    inp = {
        "tr_id": tr_id,
    }
    inp.update(params)

    return {"header": headers, "body": {"input": inp}}


# iv, ekey, encrypt 는 각 기능 메소드 파일에 저장할 수 있도록 dict에서 return 하도록
def system_resp(data: str) -> Any:
    """웹소켓 시스템 메시지(JSON: 구독 응답·PINGPONG)를 SysMsg namedtuple 로 해석한다.

    샘플 호환, 봇에서는 사용하지 않음. 구독 응답의 output 에 있는 iv/key 는 이후 암호화된 실시간
    데이터 복호화(aes_cbc_base64_dec)에 쓴다.

    Args:
        data: 수신한 원문 JSON 문자열.

    Returns:
        SysMsg(isOk, tr_id, tr_key, isUnSub, isPingPong, tr_msg, iv, ekey, encrypt).

    Raises:
        json.JSONDecodeError: JSON 이 아닐 때. KeyError: 필수 필드가 없을 때.
    """
    isPingPong = False
    isUnSub = False
    isOk = False
    tr_msg = None
    tr_key = None
    encrypt, iv, ekey = None, None, None

    rdic = json.loads(data)

    tr_id = rdic["header"]["tr_id"]
    if tr_id != "PINGPONG":
        tr_key = rdic["header"]["tr_key"]
        encrypt = rdic["header"]["encrypt"]
    if rdic.get("body", None) is not None:
        isOk = True if rdic["body"]["rt_cd"] == "0" else False
        tr_msg = rdic["body"]["msg1"]
        # 복호화를 위한 key 를 추출
        if "output" in rdic["body"]:
            iv = rdic["body"]["output"]["iv"]
            ekey = rdic["body"]["output"]["key"]
        isUnSub = True if tr_msg[:5] == "UNSUB" else False
    else:
        isPingPong = True if tr_id == "PINGPONG" else False

    nt2 = namedtuple(
        "SysMsg",
        [
            "isOk",
            "tr_id",
            "tr_key",
            "isUnSub",
            "isPingPong",
            "tr_msg",
            "iv",
            "ekey",
            "encrypt",
        ],
    )
    d = {
        "isOk": isOk,
        "tr_id": tr_id,
        "tr_key": tr_key,
        "tr_msg": tr_msg,
        "isUnSub": isUnSub,
        "isPingPong": isPingPong,
        "iv": iv,
        "ekey": ekey,
        "encrypt": encrypt,
    }

    return nt2(**d)


def aes_cbc_base64_dec(key: Optional[str], iv: Optional[str], cipher_text: str) -> str:
    """암호화된 웹소켓 실시간 데이터(AES-256-CBC, base64) 복호화 (샘플 호환, 봇에서는 사용하지 않음).

    Args:
        key: 구독 응답에서 받은 키 문자열.
        iv: 구독 응답에서 받은 IV 문자열.
        cipher_text: base64 암호문.

    Returns:
        복호화한 UTF-8 평문.

    Raises:
        AttributeError: key 또는 iv 가 None 일 때 (원본 샘플 동작 유지).
    """
    if key is None or iv is None:
        raise AttributeError("key and iv cannot be None")

    cipher = AES.new(key.encode("utf-8"), AES.MODE_CBC, iv.encode("utf-8"))
    return bytes.decode(unpad(cipher.decrypt(b64decode(cipher_text)), AES.block_size))


#####
open_map: dict = {}


def add_open_map(
        name: str,
        request: Callable[[str, str, ...], (dict, list[str])],
        data: str | list[str],
        kwargs: Optional[dict] = None,
) -> None:
    """웹소켓 구독 목록(open_map)에 요청 함수와 종목을 추가 (샘플 호환, 봇에서는 사용하지 않음).

    Args:
        name: 구독 이름 (보통 요청 함수 이름).
        request: (tr_type, tr_key, **kwargs) → (요청 메시지, 컬럼 목록) 을 돌려주는 함수.
        data: 종목코드 하나 또는 목록. 다른 타입은 무시한다.
        kwargs: request 에 넘길 추가 인자 (첫 등록 때 값만 유지).
    """
    if open_map.get(name, None) is None:
        open_map[name] = {
            "func": request,
            "items": [],
            "kwargs": kwargs,
        }

    if type(data) is list:
        open_map[name]["items"] += data
    elif type(data) is str:
        open_map[name]["items"].append(data)


data_map: dict = {}


def add_data_map(
        tr_id: str,
        columns: Optional[list] = None,
        encrypt: Optional[str] = None,
        key: Optional[str] = None,
        iv: Optional[str] = None,
) -> None:
    """TR_ID 별 실시간 데이터 해석 정보(data_map: 컬럼·암호화 여부·키·IV)를 갱신한다.

    샘플 호환, 봇에서는 사용하지 않음. None 인 인자는 기존 값을 유지한다.

    Args:
        tr_id: 실시간 TR_ID.
        columns: '^' 구분 데이터의 컬럼 이름 목록.
        encrypt: 암호화 여부 ('Y'/'N', 시스템 메시지 header.encrypt).
        key: 복호화 키.
        iv: 복호화 IV.
    """
    if data_map.get(tr_id, None) is None:
        data_map[tr_id] = {"columns": [], "encrypt": False, "key": None, "iv": None}

    if columns is not None:
        data_map[tr_id]["columns"] = columns

    if encrypt is not None:
        data_map[tr_id]["encrypt"] = encrypt

    if key is not None:
        data_map[tr_id]["key"] = key

    if iv is not None:
        data_map[tr_id]["iv"] = iv


class KISWebSocket:
    """KIS 실시간 웹소켓 클라이언트 (공식 샘플). 봇에서는 사용하지 않음(샘플 호환).

    subscribe() 로 open_map 에 구독을 쌓고 start() 로 접속·구독·수신 루프를 돈다. 수신 데이터는
    on_result(ws, tr_id, DataFrame, data_map[tr_id]) 콜백으로 전달된다.
    """

    api_url: str = ""
    on_result: Callable[
        [websockets.ClientConnection, str, pd.DataFrame, dict], None
    ] = None
    result_all_data: bool = False

    retry_count: int = 0
    amx_retries: int = 0

    # init
    def __init__(self, api_url: str, max_retries: int = 3) -> None:
        """웹소켓 클라이언트 설정.

        Args:
            api_url: 웹소켓 도메인(getTREnv().my_url_ws) 뒤 경로.
            max_retries: 연결 예외 시 재접속 최대 횟수.
        """
        self.api_url = api_url
        self.max_retries = max_retries

    # private
    async def __subscriber(self, ws: websockets.ClientConnection) -> None:
        """수신 루프. '0'/'1' 로 시작하면 실시간 데이터('|' 구분, 필요 시 복호화 후 '^' CSV),
        아니면 시스템 메시지(구독 응답 키 저장, PINGPONG 응답)로 처리한다."""
        async for raw in ws:
            logging.info("received message >> %s" % raw)
            show_result = False

            df = pd.DataFrame()

            if raw[0] in ["0", "1"]:
                d1 = raw.split("|")
                if len(d1) < 4:
                    raise ValueError("data not found...")

                tr_id = d1[1]

                dm = data_map[tr_id]
                d = d1[3]
                if dm.get("encrypt", None) == "Y":
                    d = aes_cbc_base64_dec(dm["key"], dm["iv"], d)

                df = pd.read_csv(
                    StringIO(d), header=None, sep="^", names=dm["columns"], dtype=object
                )

                show_result = True

            else:
                rsp = system_resp(raw)

                tr_id = rsp.tr_id
                add_data_map(
                    tr_id=rsp.tr_id, encrypt=rsp.encrypt, key=rsp.ekey, iv=rsp.iv
                )

                if rsp.isPingPong:
                    print(f"### RECV [PINGPONG] [{raw}]")
                    await ws.pong(raw)
                    print(f"### SEND [PINGPONG] [{raw}]")

                if self.result_all_data:
                    show_result = True

            if show_result is True and self.on_result is not None:
                self.on_result(ws, tr_id, df, data_map[tr_id])

    async def __runner(self) -> None:
        """접속 → open_map 전체 구독 → 수신. 예외 시 1초 후 max_retries 까지 재접속.

        Raises:
            ValueError: 구독 이름이 40개를 넘을 때 (KIS 세션당 구독 한도).
        """
        if len(open_map.keys()) > 40:
            raise ValueError("Subscription's max is 40")

        url = f"{getTREnv().my_url_ws}{self.api_url}"

        while self.retry_count < self.max_retries:
            try:
                async with websockets.connect(url) as ws:
                    # request subscribe
                    for obj in open_map.values():
                        await self.send_multiple(
                            ws, obj["func"], "1", obj["items"], obj["kwargs"]
                        )

                    # subscriber
                    await asyncio.gather(
                        self.__subscriber(ws),
                    )
            except Exception as e:
                print("Connection exception >> ", e)
                self.retry_count += 1
                await asyncio.sleep(1)

    # func
    @classmethod
    async def send(
            cls,
            ws: websockets.ClientConnection,
            request: Callable[[str, str, ...], (dict, list[str])],
            tr_type: str,
            data: str,
            kwargs: Optional[dict] = None,
    ) -> None:
        """요청 메시지 하나를 만들어 전송하고 컬럼 정보를 data_map 에 기록한 뒤 smart_sleep().

        Args:
            ws: 연결된 웹소켓.
            request: (tr_type, tr_key, **kwargs) → (요청 메시지, 컬럼 목록).
            tr_type: '1' 구독, '2' 해제.
            data: 종목코드 등 tr_key.
            kwargs: request 추가 인자.
        """
        k ={} if kwargs is None else kwargs
        msg, columns = request(tr_type, data, **k)

        add_data_map(tr_id=msg["body"]["input"]["tr_id"], columns=columns)

        logging.info("send message >> %s" % json.dumps(msg))

        await ws.send(json.dumps(msg))
        smart_sleep()

    async def send_multiple(
            self,
            ws: websockets.ClientConnection,
            request: Callable[[str, str, ...], (dict, list[str])],
            tr_type: str,
            data: list | str,
            kwargs: Optional[dict] = None,
    ) -> None:
        """data 가 문자열이면 한 번, 목록이면 항목마다 send().

        Raises:
            ValueError: data 가 str/list 가 아닐 때.
        """
        if type(data) is str:
            await self.send(ws, request, tr_type, data, kwargs)
        elif type(data) is list:
            for d in data:
                await self.send(ws, request, tr_type, d, kwargs)
        else:
            raise ValueError("data must be str or list")

    @classmethod
    def subscribe(
            cls,
            request: Callable[[str, str, ...], (dict, list[str])],
            data: list | str,
            kwargs: Optional[dict] = None,
    ) -> None:
        """구독 등록 (전역 open_map, 실제 전송은 start() 접속 시). 이름은 request.__name__"""
        add_open_map(request.__name__, request, data, kwargs)

    def unsubscribe(
            self,
            ws: websockets.ClientConnection,
            request: Callable[[str, str, ...], (dict, list[str])],
            data: list | str,
    ) -> None:
        """구독 해제 요청 (tr_type '2').

        주의: 원본 샘플 그대로 send_multiple 코루틴을 await 하지 않아 실제로는 전송되지 않는다.
        """
        self.send_multiple(ws, request, "2", data)

    # start
    def start(
            self,
            on_result: Callable[
                [websockets.ClientConnection, str, pd.DataFrame, dict], None
            ],
            result_all_data: bool = False,
    ) -> None:
        """이벤트 루프를 새로 돌려(asyncio.run) 접속·구독·수신한다. 블로킹, Ctrl+C 로 종료.

        Args:
            on_result: (ws, tr_id, DataFrame, data_map 항목) 콜백.
            result_all_data: True 면 시스템 메시지도 콜백으로 전달 (빈 DataFrame).
        """
        self.on_result = on_result
        self.result_all_data = result_all_data
        try:
            asyncio.run(self.__runner())
        except KeyboardInterrupt:
            print("Closing by KeyboardInterrupt")
