"""
자동매매 봇 관리 대시보드 API

실행:  python -m dashboard            (기본 http://127.0.0.1:8100)
환경변수:
    DASHBOARD_HOST / DASHBOARD_PORT_DEMO·_REAL   바인드 주소 (기본 127.0.0.1:8100 - 외부 노출 금지 권장)
    DASHBOARD_TOKEN                   설정 시 모든 API 에 X-Dashboard-Token 헤더 필요
    AUTO_START_BOT=1                  서버 기동 시 봇 자동 시작 (모의투자에서만 허용)
    KIS_ENV                           demo / real (서버 기동 시 고정, UI 에서 바꿀 수 없음)

계약:
- 상태 조회 API 는 봇이 쓴 BOT_STATE 스냅샷을 **읽기만** 한다 (KIS 호출 없음, 2초 폴링 가능).
- KIS 를 부르는 API(계좌·후보 시세·수동 킬 스위치)와 파일 I/O 는 asyncio.to_thread 로 돌려
  서버 이벤트 루프(=봇 루프)를 막지 않는다. 실패는 503 으로 알려 화면이 이전 값을 유지하게 한다.
- 실전 안전장치는 서버에서 검사한다: 실전 시작 '실전 시작', 수동 킬 스위치 '전량매도',
  실전 1회 주문 상한 인상 '상한 변경' 확인 문구와 .env MAX_ORDER_AMOUNT 최대치.
- request_guard 미들웨어가 Host(DNS 리바인딩)·접속 주소(루프백이 아니면 DASHBOARD_TOKEN 필수)·화면 헤더
  (X-Dashboard-Client - 다른 사이트의 단순 요청 차단)·Origin(CSRF)을 검사하고 모든 응답에 보안 헤더를 붙인다.
  DASHBOARD_TOKEN 이 있으면 /api/health 를 뺀 모든 API 가 X-Dashboard-Token 헤더를 요구한다.
  교차 출처 읽기(CORS)는 /api/health 만 반대편 대시보드에. 실전은 API 문서를 닫는다.
- 응답에는 이 PC 의 경로(사용자 이름이 들어간다)를 싣지 않는다 (`_public_text`).
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path, PurePath
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import urlsplit

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request  # noqa: E402
from fastapi.encoders import jsonable_encoder  # noqa: E402
from fastapi.exceptions import RequestValidationError  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse, Response  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402

import main as bot  # noqa: E402
from strategy_builder.runtime import BOT_STATE, LOG_BUFFER, BotSettings, SettingsError, notify, profile  # noqa: E402
from strategy_builder.runtime.log_analysis import (  # noqa: E402
    analyze,
    parse_jsonl_line,
    write_report_text,
)
from strategy_builder.runtime import news_auto, news_stance  # noqa: E402
from strategy_builder.runtime.news_stance import STATUS_LABELS, StanceView  # noqa: E402
from strategy_builder.runtime.presets import PRESETS, match_preset  # noqa: E402
from strategy_builder.runtime.settings import MAX_WATCHLIST  # noqa: E402
from strategy_builder.runtime.shadow_report import shadow_summary  # noqa: E402
from strategy_builder.runtime.universe import VERIFIED_AT, catalog  # noqa: E402
from strategy_builder.runtime.logfiles import setup_file_logging, teardown_file_logging  # noqa: E402

from .controller import BotController  # noqa: E402
from strategy_builder.runtime.alloc_state import AllocState  # noqa: E402
from strategy_builder.runtime.overnight import OvernightState  # noqa: E402
from strategy_builder.strategies.news import (  # noqa: E402
    FACTOR_LABELS,
    GRADE_LABELS,
    SATELLITE_NAMES,
    NewsLimits,
    describe_tilt,
    stance_weights,
)
from .schemas import (  # noqa: E402
    AccountResponse,
    ActionResponse,
    AllocResponse,
    AllocResumeRequest,
    HealthResponse,
    KillSwitchRequest,
    LogReportResponse,
    LogsResponse,
    LogSummaryResponse,
    NewsOverrideRequest,
    NewsAutoModel,
    NewsResponse,
    OvernightResponse,
    OvernightResumeRequest,
    PresetModel,
    PresetsResponse,
    ReviewsResponse,
    UniverseQuotesResponse,
    UniverseResponse,
    SettingsModel,
    SettingsResponse,
    SettingsUpdateRequest,
    ShadowResponse,
    StartRequest,
    StatusResponse,
)

logger = logging.getLogger("dashboard")
STATIC_DIR = Path(__file__).resolve().parent / "static"
REAL_START_CONFIRM = "실전 시작"
KILL_CONFIRM = "전량매도"
CAP_CONFIRM = "상한 변경"
BUDGET_CONFIRM = "예산 변경"  # 실전 자산배분·오버나잇 예산 인상
ALLOC_CONFIRM = "자산배분 전환"  # 실전 전략을 자산배분으로 (킬 스위치가 낙폭 한도로 바뀜)
ROTATION_CONFIRM = "순환 전환"  # 실전 자산배분 시그널을 추세 순환(rotation)으로 (늘 100% 투자 - 현금 구간이 없다)
NEWS_CONFIRM = "스탠스 한도 변경"  # 실전 뉴스 스탠스 한도(기울기·위성 종목당·위성 합계) 인상
OVERNIGHT_CONFIRM = "오버나잇 켜기"  # 실전 오버나잇 켜기 (남은 현금 전체로 밤새 ETF 보유)
RESUME_CONFIRM = "재개"  # 자산배분·오버나잇 낙폭 정지 풀기
# 화면(app.js api())이 모든 /api 요청에 붙이는 헤더. 다른 사이트의 <img>·<form> 같은 단순 요청은 사용자 정의 헤더를
# 붙일 수 없고, fetch 로 붙이면 CORS 사전 요청이 필요한데 허용하지 않는다 - 그래서 이 헤더가 있으면 이 화면이 보낸 것
CLIENT_HEADER = "X-Dashboard-Client"
_DOCS_PATHS = ("/api/docs", "/api/docs/oauth2-redirect", "/api/openapi.json")  # 브라우저로 여는 문서 (실전은 닫음)
_HEADER_FREE_API = ("/api/health", *_DOCS_PATHS)  # 화면 헤더 없이 받는 API


def _path_re(p: PurePath) -> str:
    """경로 p 를 찾는 정규식 조각 - 구분자는 \\ 와 / 를 같게, repr·JSON 처럼 \\ 가 겹쳐도 (대소문자는 플래그로).

    POSIX 경로(``/home/user``)처럼 구분자로 시작하면 맨 앞 구분자도 패턴에 넣고, 앞에 이름 글자가 붙은 자리
    (``pytest-of-user`` 같은 이름의 일부)는 잡지 않는다. 빼면 ``home/user`` 가 다른 경로 한가운데에서도 맞아
    '/~' 같은 깨진 문구가 된다.
    """
    s = str(p)
    body = r"[\\/]+".join(re.escape(part) for part in re.split(r"[\\/]+", s) if part)
    if re.match(r"[\\/]", s):
        return r"(?<![\w.-])[\\/]+" + body
    return body


# 응답에서 이 PC 의 경로를 줄이는 규칙 (프로젝트 폴더 안 → 상대 경로, 그 밖 → 홈을 ~ 로). 프로젝트를 먼저 - 홈 아래에 있다
_PATH_RULES = [
    (re.compile(_path_re(profile.PROJECT_ROOT) + r"[\\/]+", re.IGNORECASE), ""),
    (re.compile(_path_re(profile.PROJECT_ROOT) + r"(?![\w.-])", re.IGNORECASE), "."),
    (re.compile(_path_re(Path.home()) + r"(?![\w.-])", re.IGNORECASE), "~"),
]


def _public_text(text: str) -> str:
    """응답에 실을 문구에서 이 PC 의 경로(Windows 사용자 이름이 들어간다)를 줄인다.

    Args:
        text: 경로·오류 문구·스택 트레이스 등.

    Returns:
        프로젝트 폴더 안 경로는 상대 경로(폴더 자체는 '.'), 그 밖의 홈 아래 경로는 '~' 로 시작하게 바꾼 문구.
    """
    for pattern, repl in _PATH_RULES:
        text = pattern.sub(repl, text)
    return text


def _public(obj: Any) -> Any:
    """dict·list 안의 모든 문자열에 `_public_text` 를 적용한 사본 (로그 분석 결과·로그 줄·이벤트용)."""
    if isinstance(obj, str):
        return _public_text(obj)
    if isinstance(obj, dict):
        return {k: _public(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_public(v) for v in obj]
    return obj


def _install_log_buffer() -> None:
    """루트 로거에 화면용 메모리 로그 버퍼(LOG_BUFFER)를 한 번만 붙이고 레벨을 최소 INFO 로 맞춘다.

    /api/logs 가 이 버퍼를 읽는다. 이미 붙어 있으면 중복 추가하지 않는다.
    """
    root = logging.getLogger()
    if LOG_BUFFER not in root.handlers:
        root.addHandler(LOG_BUFFER)
    if root.level > logging.INFO or root.level == logging.NOTSET:
        root.setLevel(logging.INFO)


async def _news_auto_loop(controller: BotController) -> None:
    """뉴스 자동 분석 확인 루프 - `news_auto.CHECK_SEC` 마다 `AUTO.tick` 을 스레드에서 부른다 (취소될 때까지).

    설정(`news_auto` 와 `news_enabled` 의 AND)은 매번 컨트롤러에서 읽는다. `AUTO`·`CHECK_SEC` 도 부를 때마다
    모듈에서 읽는다. tick 의 어떤 예외도 로그만 남기고 계속 돈다 (뉴스 스탠스 계약: 실패 = 중립, 대시보드는 멈추지 않는다).

    Args:
        controller: 설정을 읽을 봇 컨트롤러.
    """
    while True:
        try:
            s = controller.settings
            await asyncio.to_thread(news_auto.AUTO.tick, s.news_auto and s.news_enabled)
        except Exception:
            logger.exception("뉴스 자동 분석 확인 중 오류 (다음 주기에 다시)")
        await asyncio.sleep(news_auto.CHECK_SEC)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """서버 기동·종료 처리 (FastAPI lifespan).

    기동: 로그 버퍼·파일 로그(logs/<env>/)·디스코드 알림(DISCORD_WEBHOOK_URL 이 있으면) 설치 → 계좌별 설정 로드 → BotController 를
    ``app.state.controller`` 에 둔다. 설정 파일이 깨졌거나 .env 최대치와 맞지 않으면 기본값으로
    뜨고 오류 이벤트를 남긴다(봇은 정지 상태, 화면에서 고쳐 저장). AUTO_START_BOT=1 이면
    모의에서만 봇을 자동 시작하고 실전에서는 무시한다('실전 시작' 확인을 우회하지 않게).
    뉴스 자동 분석 확인 루프(1분)를 띄운다. 종료: 그 루프를 멈추고 실행 중인 자식이 있으면 끝낸 뒤,
    봇 정지(처리 중 틱 대기 + 20초 뒤 취소), 남은 알림 보내기(최대 3초), 파일 로그 해제.

    Args:
        app: 컨트롤러를 붙일 FastAPI 앱.

    Yields:
        None - 서버가 요청을 처리하는 동안.
    """
    _install_log_buffer()
    setup_file_logging()
    notify.install()  # DISCORD_WEBHOOK_URL 이 있을 때만
    try:
        settings = BotSettings.load()
    except (SettingsError, ValueError, OSError) as e:
        # 설정 파일이 깨졌거나 .env 최대치와 맞지 않아도 대시보드는 떠야 고칠 수 있다 (봇은 정지 상태)
        logger.error("설정 파일을 읽지 못해 기본값을 씁니다: %s", e)
        BOT_STATE.add_event("error", f"설정 파일 오류로 기본값 사용 - 설정에서 확인 후 저장하세요: {e}")
        settings = BotSettings.defaults_for(profile.current())
    controller = BotController(settings)
    app.state.controller = controller
    logger.info("대시보드 시작 (env=%s)", controller.env_dv)
    if os.environ.get("AUTO_START_BOT", "").strip() == "1":
        if controller.is_real:
            logger.warning("AUTO_START_BOT 은 실전 모드에서 무시됩니다 (UI 에서 확인 후 시작)")
        else:
            await controller.start()
    auto_task = asyncio.create_task(_news_auto_loop(controller))
    try:
        yield
    finally:
        auto_task.cancel()
        await asyncio.gather(auto_task, return_exceptions=True)
        try:
            await asyncio.to_thread(news_auto.AUTO.stop)  # 실행 중인 자식이 있으면 끝낸다 (taskkill 로 잠깐 걸릴 수 있다)
        except Exception:
            logger.exception("뉴스 자동 분석 종료 처리 실패")
        await controller.stop()  # 처리 중 틱 대기 + 정리 시간 (취소되더라도 세션은 남은 포지션 보고까지 마친다)
        await asyncio.to_thread(notify.uninstall)  # 남은 알림을 잠깐(최대 3초) 보낸다
        teardown_file_logging()


app = FastAPI(title="KIS 자동매매 대시보드", lifespan=lifespan, docs_url="/api/docs", openapi_url="/api/openapi.json")


def _peer_url() -> str:
    """반대편(모의↔실전) 대시보드 주소. DASHBOARD_PEER_URL 로 덮어쓸 수 있다."""
    explicit = os.environ.get("DASHBOARD_PEER_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    host = os.environ.get("DASHBOARD_HOST", "127.0.0.1")
    return f"http://{host}:{profile.port(profile.other())}"


def _peer_origins() -> Set[str]:
    """/api/health 를 교차 조회해도 되는 출처: 두 대시보드 포트 × (루프백 이름·바인드 주소·추가 허용 Host).

    반대편 탭 화면이 이 서버의 /api/health 만 읽는다. 다른 API 는 같은 출처에서만 (예전엔 전역 CORS 라 반대편 포트의
    페이지가 계좌·설정·로그까지 읽을 수 있었다). .env 포트를 반영하도록 매 요청 계산한다.
    """
    extra = {h.strip().lower() for h in os.environ.get("DASHBOARD_ALLOWED_HOSTS", "").split(",") if h.strip()}
    hosts = ({"127.0.0.1", "localhost", os.environ.get("DASHBOARD_HOST", "127.0.0.1").strip().lower()} | extra) \
        - {"0.0.0.0", "::", ""}
    return {f"http://{h}:{profile.port(p)}" for h in hosts for p in ("demo", "real")}


def _origin_of(url: str) -> str:
    """URL 의 출처(scheme://host:port), http(s) 가 아니면 빈 문자열."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme in ("http", "https") and parts.netloc else ""


def _csp() -> str:
    """화면 CSP: 스크립트·스타일·이미지는 이 서버 것만, 연결은 이 서버와 반대편 대시보드(/api/health), 틀 안에 넣기 금지."""
    peer = _origin_of(_peer_url())
    return ("default-src 'self'; img-src 'self' data:; "
            f"connect-src 'self'{f' {peer}' if peer else ''}; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'none'; object-src 'none'")


_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _loopback_client(request: Request) -> bool:
    """접속한 쪽이 이 PC(루프백 127.0.0.0/8·::1, IPv4 사상 주소 포함)인지. 주소를 모르거나 IP 가 아니면 외부로 본다."""
    try:
        ip = ipaddress.ip_address(request.client.host if request.client else "")
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def _allowed_hosts() -> Optional[Set[str]]:
    """Host 헤더 허용 목록. 루프백에 묶였으면 루프백 이름만 (DNS 리바인딩 차단), 외부에 열었으면 검사 안 함

    DASHBOARD_HOST(바인드 주소)와 DASHBOARD_ALLOWED_HOSTS(쉼표 구분, 소문자 비교)를 매 요청 읽는다.
    0.0.0.0/:: 바인드에 추가 허용 목록이 없으면 None(검사 안 함)을 돌려준다.
    """
    bind = os.environ.get("DASHBOARD_HOST", "127.0.0.1").strip()
    extra = {h.strip().lower() for h in os.environ.get("DASHBOARD_ALLOWED_HOSTS", "").split(",") if h.strip()}
    if bind in ("0.0.0.0", "::") and not extra:
        return None
    return _LOOPBACK_HOSTS | {bind.lower()} | extra


def _blocked(request: Request) -> Optional[Response]:
    """request_guard 의 검사. 막을 요청이면 오류 응답, 통과면 None.

    1. Host: 악성 도메인을 127.0.0.1 로 돌리는 DNS 리바인딩 차단 (403)
    2. 접속 주소: 루프백이 아니면 DASHBOARD_TOKEN 이 설정돼 있어야 한다 - 화면도 주지 않는다 (403). uvicorn 을 직접
       0.0.0.0 으로 띄우는 등 실행 진입점(__main__)의 검사를 거치지 않아도 앱이 막는다
    3. 실전은 API 문서를 닫는다 (404)
    4. /api 는 화면 헤더(X-Dashboard-Client)가 있어야 한다 - 다른 사이트의 단순 요청이 KIS 조회를 쏟거나(호출 한도를
       먹어 봇의 손절이 늦어짐) 변경 요청을 보내지 못하게 (403). /api/health(반대편 탭 교차 조회)·문서는 제외
    5. 변경 요청(POST/PUT/DELETE)은 Origin 이 있으면 같은 출처만 (403)
    """
    host_header = (request.headers.get("host") or "").lower()
    hostname = host_header.rsplit(":", 1)[0].strip("[]") if not host_header.startswith("[") else \
        host_header[1:host_header.find("]")]
    allowed = _allowed_hosts()
    if allowed is not None and hostname not in allowed:
        return JSONResponse({"detail": "허용되지 않은 Host"}, status_code=403)
    if not _loopback_client(request) and not os.environ.get("DASHBOARD_TOKEN"):
        return JSONResponse({"detail": "이 PC 밖에서 접속하려면 DASHBOARD_TOKEN 을 설정하세요"}, status_code=403)
    path = request.url.path
    if path in _DOCS_PATHS and profile.current() == "real":
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    if path.startswith("/api/") and path not in _HEADER_FREE_API and not request.headers.get(CLIENT_HEADER):
        return JSONResponse({"detail": "대시보드 화면에서만 부를 수 있습니다"}, status_code=403)
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        if origin and origin.lower() not in (f"http://{host_header}", f"https://{host_header}"):
            return JSONResponse({"detail": "다른 출처의 요청은 허용하지 않습니다"}, status_code=403)
    return None


def _secure(request: Request, response: Response) -> Response:
    """모든 응답에 보안 헤더를 붙인다 (막은 응답 포함).

    MIME 추측 금지(nosniff), 다른 사이트의 틀(iframe) 안에 넣기 금지(속여서 '전량매도'를 누르게 하는 것 방지),
    리퍼러는 같은 출처만, CSP(`_csp`). Swagger 문서는 CDN 스크립트를 써서 CSP 를 붙이지 않는다(실전은 문서를 닫음).
    /api/health 는 반대편 대시보드 출처에만 교차 읽기를 허용한다.
    """
    h = response.headers
    h["X-Content-Type-Options"] = "nosniff"
    h["X-Frame-Options"] = "DENY"
    h["Referrer-Policy"] = "same-origin"
    path = request.url.path
    if path not in _DOCS_PATHS:
        h["Content-Security-Policy"] = _csp()
    if path == "/api/health":
        h["Vary"] = "Origin"
        origin = request.headers.get("origin") or ""
        if origin.lower() in _peer_origins():
            h["Access-Control-Allow-Origin"] = origin
    return response


@app.middleware("http")
async def request_guard(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    """
    다른 사이트·다른 PC 가 이 대시보드를 부르지 못하게 하고(`_blocked`), 모든 응답에 보안 헤더를 붙인다(`_secure`).

    정적 파일을 포함한 모든 HTTP 요청에 적용된다. 토큰 검사(require_token)와는 별개다.

    Args:
        request: 들어온 요청.
        call_next: 다음 미들웨어/라우트 호출.

    Returns:
        통과하면 다음 단계의 응답, 막으면 403/404 JSON (``허용되지 않은 Host`` / ``이 PC 밖에서 접속하려면 …`` /
        ``대시보드 화면에서만 부를 수 있습니다`` / ``다른 출처의 요청은 허용하지 않습니다``).
    """
    return _secure(request, _blocked(request) or await call_next(request))


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    """요청 검증 오류(422) - 받은 값은 되돌려 쓰지 않는다 (화면은 loc·msg 만 쓴다).

    FastAPI 기본 처리기는 오류마다 받은 값(input)을 그대로 싣는데, JSON 본문의 Infinity·NaN 은 응답 JSON 으로 바꿀 수
    없어 500 이 났다.
    """
    errors = [{k: e[k] for k in ("type", "loc", "msg") if k in e} for e in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(errors)})


@app.get("/api/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    """반대편 대시보드 탭에 표시할 최소 상태 (토큰·화면 헤더 불필요, 계좌 정보 없음)

    반대편(모의↔실전) 대시보드 출처에만 CORS 교차 조회를 허용하는 유일한 API 다(`_secure`).
    BOT_STATE 스냅샷의 상태 문구와 실행 여부만 돌려주며 KIS 를 호출하지 않는다.
    """
    c = ctl()
    return HealthResponse(profile=profile.current(), label=profile.LABELS[profile.current()],
                          running=c.running, status=BOT_STATE.snapshot()["status_label"])


# =============================================================================
# 인증 (선택)
# =============================================================================

def require_token(x_dashboard_token: Optional[str] = Header(default=None)) -> None:
    """DASHBOARD_TOKEN 이 설정돼 있으면 X-Dashboard-Token 헤더를 검사하는 의존성.

    토큰이 설정되지 않았으면 통과한다. 비교는 hmac.compare_digest(타이밍 공격 방지)로, 바이트끼리 한다 -
    문자열끼리면 ASCII 가 아닌 글자에서 TypeError 가 나 401 대신 500 이 됐다.

    Args:
        x_dashboard_token: X-Dashboard-Token 요청 헤더 값.

    Raises:
        HTTPException: 401 - 토큰이 없거나 다를 때.
    """
    expected = os.environ.get("DASHBOARD_TOKEN", "")
    if not expected:
        return
    if not x_dashboard_token or not hmac.compare_digest(x_dashboard_token.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="대시보드 토큰이 필요합니다")


def ctl() -> BotController:
    """lifespan 이 만든 봇 컨트롤러 (``app.state.controller``)."""
    controller: BotController = app.state.controller
    return controller


# =============================================================================
# API
# =============================================================================

@app.get("/api/status", response_model=StatusResponse, dependencies=[Depends(require_token)])
async def status(events_after: Optional[int] = Query(None, ge=0, description="이 seq 보다 새 이벤트만"),
                 equity_after: Optional[int] = Query(None, ge=0, description="이 시각(epoch ms)보다 새 자산 점만"),
                 ) -> StatusResponse:
    """봇 상태·설정·계좌 프로필 (화면 2초 폴링용)

    BOT_STATE 스냅샷(상태·이벤트·포지션·자산 추이)을 읽기만 하며 KIS 를 호출하지 않는다.
    증분 조회: ``events_after`` 를 주면 그보다 seq 가 큰 이벤트만, ``equity_after`` 를 주면 그 시각 뒤 자산 점만
    보낸다(2초마다 같은 이벤트 300건·자산 400점을 다시 보내지 않게). 없으면 최신 이벤트 EVENTS_SEND_MAX 건과
    최대 400점으로 줄인 자산 추이(처음·마지막·최저점 유지). ``bot.event_seq`` 가 화면이 가진 seq 보다 작거나
    ``bot.started_at`` 이나 ``instance_id``(대시보드 서버 실행마다 다름)가 바뀌면 상태가 초기화된 것이므로
    화면은 파라미터 없이 다시 받는다. 거르는 일은 BOT_STATE 잠금 안에서 한다.
    현재 적용 중인 1회 주문 상한과 설정 가능한 최대치(.env MAX_ORDER_AMOUNT), 반대편 대시보드 주소도 함께 준다.
    토큰 설정 시 401.
    """
    c = ctl()
    snap = _thin_equity(BOT_STATE.snapshot(events_after=events_after, equity_after=equity_after,
                                           events_limit=EVENTS_SEND_MAX))
    snap["events"] = _public(snap.get("events") or [])  # 오류 이벤트 문구에 파일 경로가 들어갈 수 있다
    return StatusResponse(
        server_time=datetime.now().isoformat(timespec="seconds"),
        env_dv=c.env_dv,
        is_real=c.is_real,
        profile=profile.current(),
        profile_label=profile.LABELS[profile.current()],
        peer_label=profile.LABELS[profile.other()],
        peer_url=_peer_url(),
        max_order_amount=bot.MAX_ORDER_AMOUNT,
        max_order_ceiling=profile.order_ceiling(),
        pairs_effective=c.settings.effective_pairs(),
        running=c.running,
        auth_required=bool(os.environ.get("DASHBOARD_TOKEN")),
        instance_id=INSTANCE_ID,
        bot=snap,
        settings=SettingsModel(**c.settings.to_dict()),
    )


EQUITY_POINTS_MAX = 400
INSTANCE_ID = uuid.uuid4().hex  # 이 서버 실행의 id - 화면이 서버 재시작(이벤트 seq 처음부터)을 알아채게
EVENTS_SEND_MAX = 80  # 화면 이벤트 목록 길이 (BOT_STATE 는 300건 보관)


def _thin_equity(snap: Dict[str, Any], limit: int = EQUITY_POINTS_MAX) -> Dict[str, Any]:
    """자산 추이 점을 균등 간격으로 줄인다 (처음·마지막 점과 최저점은 유지 - 킬 스위치 근접을 가리지 않게)

    Args:
        snap: BOT_STATE.snapshot() 결과. ``equity`` 는 [시각, 자산] 쌍 목록이며, 줄일 때는
            이 dict 의 ``equity`` 를 제자리에서 바꾼다.
        limit: 남길 최대 점 수(대략값 - 균등 간격 점 + 필수 점).

    Returns:
        같은 snap 객체.
    """
    eq = snap.get("equity") or []
    if len(eq) <= limit:
        return snap
    step = len(eq) / (limit - 2)
    keep = {0, len(eq) - 1, min(range(len(eq)), key=lambda i: eq[i][1])}
    keep.update(int(i * step) for i in range(limit - 2))
    snap["equity"] = [eq[i] for i in sorted(keep)]
    return snap


@app.post("/api/bot/start", response_model=ActionResponse, dependencies=[Depends(require_token)])
async def start_bot(req: StartRequest) -> ActionResponse:
    """봇 시작 (서버 이벤트 루프 위 asyncio 태스크, 서비스 모드)

    실전 계좌 프로세스에서는 확인 문구 '실전 시작' 이 있어야 시작한다(서버 검사).
    시작 직전 현재 설정을 main 전역에 다시 적용한다.

    오류: 409 이미 실행 중, 400 실전 확인 문구 불일치, 401 토큰.
    """
    c = ctl()
    if c.running:
        raise HTTPException(status_code=409, detail="이미 실행 중입니다")
    if c.is_real and (req.confirm or "").strip() != REAL_START_CONFIRM:
        raise HTTPException(status_code=400, detail=f"실전 모드입니다. 확인 문구 '{REAL_START_CONFIRM}' 를 입력하세요")
    await c.start()
    return ActionResponse(ok=True, message="봇을 시작했습니다")


@app.post("/api/bot/stop", response_model=ActionResponse, dependencies=[Depends(require_token)])
async def stop_bot() -> ActionResponse:
    """봇 정지 (stop_event 로 요청, 30초 안에 안 끝나면 취소)

    이미 정지 상태면 ok=True 와 안내 문구만 돌려준다. 보유 포지션을 청산하지 않는다.
    본문이 없는 변경 요청이라 request_guard 의 Origin 검사로 CSRF 를 막는다. 토큰 설정 시 401.
    """
    c = ctl()
    if not c.running:
        return ActionResponse(ok=True, message="이미 정지 상태입니다")
    await c.stop()
    return ActionResponse(ok=True, message="봇을 정지했습니다")


@app.post("/api/kill-switch", response_model=ActionResponse, dependencies=[Depends(require_token)])
async def kill_switch(req: KillSwitchRequest) -> ActionResponse:
    """수동 킬 스위치 - 미체결 취소 후 보유 종목 전량 시장가 매도, 봇 정지

    확인 문구 '전량매도' 가 있어야 한다(서버 검사). 봇이 운영 중이면 그 세션의 킬 스위치를,
    아니면 일회용 킬 스위치를 만들어 발동한다(KIS 호출은 asyncio.to_thread). 실제 주문이 나간다.
    세션 밖에서 누르면 봇도 멈춘다. 이미 발동된 세션이거나 팔지 못한 종목이 있으면 ok=False(종목을 문구에).

    오류: 400 확인 문구 불일치, 503 KIS 인증 실패 등, 401 토큰.
    """
    if req.confirm.strip() != KILL_CONFIRM:
        raise HTTPException(status_code=400, detail=f"확인 문구 '{KILL_CONFIRM}' 를 입력하세요")
    c = ctl()
    try:
        result = await c.manual_kill_switch()
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    if result == "already_triggered":
        return ActionResponse(ok=False, message="이미 킬 스위치가 발동된 세션입니다")
    if c.last_kill_failed:
        return ActionResponse(ok=False, message=f"매도하지 못한 종목: {', '.join(c.last_kill_failed)} - "
                                                "계좌를 확인하고 직접 매도하세요")
    return ActionResponse(ok=True, message="전량 매도 주문을 보냈습니다. 계좌를 확인하세요")


@app.get("/api/alloc", response_model=AllocResponse, dependencies=[Depends(require_token)])
async def alloc() -> AllocResponse:
    """자산배분 현황: 봇이 쓴 계획·마지막 재조정·낙폭(BOT_STATE) + 상태 파일(고점·정지·마지막 재조정)

    KIS 호출 없음 (봇이 기록한 것만 읽는다). 오류: 401 토큰.
    """
    state = await asyncio.to_thread(AllocState().load)
    return AllocResponse(alloc=BOT_STATE.snapshot(events_limit=0)["alloc"], state=state.to_dict())


@app.post("/api/alloc/resume", response_model=ActionResponse, dependencies=[Depends(require_token)])
async def alloc_resume(req: AllocResumeRequest) -> ActionResponse:
    """자산배분 낙폭 정지 풀기 - 고점을 지금 자산으로 다시 잡는다 (봇 시작은 따로)

    확인 문구 '재개' 가 있어야 한다(서버 검사). 지금 자산은 KIS 계좌 조회로 구한다(총평가 − 대상 밖 보유).
    입출금으로 고점이 어긋났을 때도 쓴다. 오류: 400 확인 문구, 409 봇 실행 중, 503 인증·계좌 조회 실패, 401 토큰.
    """
    if req.confirm.strip() != RESUME_CONFIRM:
        raise HTTPException(status_code=400, detail=f"확인 문구 '{RESUME_CONFIRM}' 를 입력하세요")
    c = ctl()
    if c.running:
        raise HTTPException(status_code=409, detail="봇이 실행 중입니다 - 정지한 뒤 재개하세요")
    try:
        peak = await c.resume_alloc()
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    return ActionResponse(ok=True, message=f"자산배분을 재개했습니다 (고점 {peak:,.0f}원). 봇을 시작하세요")


@app.get("/api/overnight", response_model=OvernightResponse, dependencies=[Depends(require_token)])
async def overnight() -> OvernightResponse:
    """오버나잇 현황: 봇이 쓴 보유 기록·지난밤/오늘 결과·누적·낙폭(BOT_STATE) + 상태 파일(보유 기록·누적·고점·정지)

    KIS 호출 없음 (봇이 기록한 것만 읽는다). 오류: 401 토큰.
    """
    state = await asyncio.to_thread(OvernightState().load)
    return OvernightResponse(overnight=BOT_STATE.snapshot(events_limit=0)["overnight"], state=state.to_dict())


@app.post("/api/overnight/resume", response_model=ActionResponse, dependencies=[Depends(require_token)])
async def overnight_resume(req: OvernightResumeRequest) -> ActionResponse:
    """오버나잇 낙폭 정지 풀기 - 지금 누적 손익을 새 고점으로 (봇 시작은 따로)

    확인 문구 '재개' 가 있어야 한다(서버 검사). KIS 호출 없음(상태 파일만). 도는 세션은 자기 상태를 들고 있다가 덮어쓰므로
    봇을 정지한 뒤에만 된다. 오류: 400 확인 문구, 409 봇 실행 중·상태 파일 깨짐, 401 토큰.
    """
    if req.confirm.strip() != RESUME_CONFIRM:
        raise HTTPException(status_code=400, detail=f"확인 문구 '{RESUME_CONFIRM}' 를 입력하세요")
    c = ctl()
    if c.running:
        raise HTTPException(status_code=409, detail="봇이 실행 중입니다 - 정지한 뒤 재개하세요")
    try:
        peak = await c.resume_overnight()
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    return ActionResponse(ok=True, message=f"오버나잇을 재개했습니다 (누적 {peak:+,.0f}원을 새 고점으로). 봇을 시작하세요")


def _news_preview(view: StanceView, plan: Any, limits: NewsLimits) -> Optional[str]:
    """'지금 스탠스라면' 자산배분 비중 변화 한 줄 (계획이 없거나 스탠스가 없으면 None).

    봇이 쓴 오늘 계획의 기본 비중에 자산배분 요인 세기 G 를 적용해 본다 - 실행기와 같은 공용 함수(`stance_weights`)라서
    한도 검사도 같다. 적용 여부(켜짐·오늘 끔)와 무관하게 계산한다 (화면이 '적용 안 됨'을 붙인다).

    Args:
        view: 지금 스탠스 보기.
        plan: `BOT_STATE` 자산배분 스냅샷의 `plan` (weights·names 를 가진 dict, 없으면 {}).
        limits: 이 계좌의 뉴스 한도.

    Returns:
        비중 변화 문장, 한도 검사에 실패하면 그 사유가 든 문장, 계획이나 스탠스가 없으면 None.
    """
    if view.stance is None or not isinstance(plan, dict):
        return None
    base = plan.get("weights")
    if not isinstance(base, dict) or not base:
        return None
    names = plan.get("names")
    # rotation 계획은 늘 100% 투자 - 조정으로 현금을 만들지 않는다 (신호 없는 예전 계획 = 추세 규칙)
    core, sats, error = stance_weights(base, view.alloc, limits, fully_invested=plan.get("signal") == "rotation")
    if error:
        return _public_text(f"한도 검사 실패 - 기본 비중 그대로 ({error})")
    return describe_tilt(base, core, sats, names if isinstance(names, dict) else {})


def _news_state() -> NewsResponse:
    """뉴스 스탠스 현황을 만든다 (파일 읽기가 있어 이벤트 루프 밖 스레드에서 부른다)."""
    settings = ctl().settings
    view = news_stance.NEWS.view(settings.news_enabled)
    plan = BOT_STATE.snapshot(events_limit=0)["alloc"].get("plan")
    auto_enabled = settings.news_auto and settings.news_enabled
    try:
        a = news_auto.AUTO.status(auto_enabled)
        auto = NewsAutoModel(
            enabled=auto_enabled, state=a.state, state_label=news_auto.STATE_LABELS.get(a.state, a.state),
            attempts=a.attempts, max_attempts=news_auto.MAX_ATTEMPTS,
            started_at=a.started_at.isoformat() if a.started_at else None,
            finished_at=a.finished_at.isoformat() if a.finished_at else None, message=_public_text(a.message))
    except Exception:  # 자동 분석 상태가 뉴스 현황 전체를 막지 않게 한다
        logger.exception("뉴스 자동 분석 상태를 읽지 못함")
        auto = NewsAutoModel(
            enabled=auto_enabled, state=news_auto.IDLE, state_label=news_auto.STATE_LABELS[news_auto.IDLE],
            attempts=0, max_attempts=news_auto.MAX_ATTEMPTS, started_at=None, finished_at=None,
            message="자동 분석 상태를 읽지 못함")
    return NewsResponse(
        status=view.status, reason=_public_text(view.reason), status_label=STATUS_LABELS[view.status],
        enabled=settings.news_enabled, override=news_stance.NEWS.override_today(),
        stance=view.stance.model_dump(mode="json") if view.stance is not None else None,
        alloc=view.alloc, preview=_news_preview(view, plan, settings.news_limits()), satellites=dict(SATELLITE_NAMES),
        labels={"factors": dict(FACTOR_LABELS), "grades": {k: dict(v) for k, v in GRADE_LABELS.items()},
                "status": dict(STATUS_LABELS)}, auto=auto)


@app.get("/api/news", response_model=NewsResponse, dependencies=[Depends(require_token)])
async def news() -> NewsResponse:
    """뉴스 스탠스 현황: 상태·스탠스 내용·자산배분 요인 세기·자산배분 미리보기

    스탠스 파일(모의·실전 공용)과 이 계좌의 끄기 상태·설정을 읽는다. KIS 호출 없음 (파일 읽기뿐, mtime 캐시).
    꺼진 상태(설정 꺼짐·오늘 끔)에서도 파일이 정상이면 오늘의 스탠스를 싣는다. 오류: 401 토큰.
    """
    return await asyncio.to_thread(_news_state)


@app.post("/api/news/override", response_model=ActionResponse, dependencies=[Depends(require_token)])
async def news_override(req: NewsOverrideRequest) -> ActionResponse:
    """뉴스 스탠스 오늘 끄기 / 다시 켜기 - 이 계좌만, 날짜가 바뀌면 자동으로 풀린다

    확인 문구 없음 (끄면 뉴스 없이 지금 전략 그대로 돌아가는 방향). 상태는 config/news_override.<계좌>.json 에 원자 저장하고
    성공하면 이벤트를 남긴다. 봇은 60초 안에 새 상태를 본다 (자산배분은 15:10 재조정 때).
    오류: 500 저장 실패 (이전 상태 그대로), 401 토큰.
    """
    try:
        await asyncio.to_thread(news_stance.NEWS.set_override, req.disabled)
    except OSError as e:
        logger.error("뉴스 스탠스 끄기 상태 저장 실패: %s", e)
        raise HTTPException(status_code=500, detail=_public_text(
            f"뉴스 스탠스 끄기 상태를 저장하지 못했습니다 (파일이 잠겨 있을 수 있음): {e}")) from e
    message = "뉴스 스탠스를 오늘 껐습니다" if req.disabled else "뉴스 스탠스를 다시 켰습니다"
    logger.info("%s (%s)", message, profile.LABELS[profile.current()])
    BOT_STATE.add_event("system", message)
    return ActionResponse(ok=True, message=message)


@app.get("/api/account", response_model=AccountResponse, dependencies=[Depends(require_token)])
async def account(force: bool = False) -> AccountResponse:
    """계좌 예수금·보유 종목·미체결 주문 (KIS 조회, 10초 캐시)

    Args:
        force: True 면 캐시를 무시하고 다시 조회한다.

    조회 실패를 '보유 없음'으로 보이지 않도록 503 을 돌려 화면이 이전 값을 유지한다.
    오류: 503 인증·조회 실패, 401 토큰.
    """
    try:
        data = await ctl().account(force=force)
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    return AccountResponse(**data)


@app.get("/api/settings", response_model=SettingsResponse, dependencies=[Depends(require_token)])
async def get_settings() -> SettingsResponse:
    """현재 운영 설정 (메모리에 적용된 값, 토큰 설정 시 401)"""
    return SettingsResponse(settings=SettingsModel(**ctl().settings.to_dict()))


@app.get("/api/universe", response_model=UniverseResponse, dependencies=[Depends(require_token)])
async def universe() -> UniverseResponse:
    """관심종목 후보 ETF 목록 (체크해서 거래 대상으로 고른다)

    고정 목록(runtime/universe.py)과 검증 날짜, 관심종목 최대 개수를 돌려준다. KIS 호출 없음.
    """
    return UniverseResponse(items=catalog(), verified=VERIFIED_AT, max_watchlist=MAX_WATCHLIST)


@app.get("/api/universe/quotes", response_model=UniverseQuotesResponse, dependencies=[Depends(require_token)])
async def universe_quotes(force: bool = False) -> UniverseQuotesResponse:
    """후보 ETF 현재가·거래대금 (KIS 현재가 조회 20회 - 버튼을 누를 때만)

    화면은 자동 폴링하지 않고 사용자가 버튼을 누를 때만 부른다. 60초 캐시, 조회는
    asyncio.to_thread 로 실행된다.

    Args:
        force: True 면 캐시를 무시하고 다시 조회한다.

    오류: 503 KIS 인증 실패 등, 401 토큰.
    """
    try:
        return UniverseQuotesResponse(**await ctl().universe_quotes(force=force))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e


@app.get("/api/presets", response_model=PresetsResponse, dependencies=[Depends(require_token)])
async def presets() -> PresetsResponse:
    """설정 프리셋 목록. 화면은 선택한 값을 폼에 채우기만 하고, 저장은 기존 PUT /api/settings 로 한다
    (실전 상한 확인 등 저장 규칙을 그대로 거치게)."""
    return PresetsResponse(presets=[PresetModel(**p.to_dict()) for p in PRESETS],
                           current=match_preset(ctl().settings))


def _guarded_changes(old: BotSettings, new: BotSettings) -> List[Tuple[str, str, str, bool]]:
    """실전 확인 문구가 걸린 설정 변경 목록 [(필드, 이벤트 문구, 확인 문구, 확인이 필요한지)].

    확인이 필요한 것(실전에서만 검사): 1회 주문 상한·자산배분 1회 주문 상한 인상 '상한 변경', 자산배분·오버나잇 예산 인상
    '예산 변경', 뉴스 스탠스 한도(기울기·위성 종목당·위성 합계) 인상 '스탠스 한도 변경', 전략을 자산배분으로 바꾸기
    '자산배분 전환'(-3% 킬 스위치가 낙폭 한도로 바뀐다), 자산배분 시그널을 추세 순환(rotation)으로 바꾸기 '순환 전환'
    (현금 구간 없이 늘 100% 투자), 오버나잇 켜기 '오버나잇 켜기'(남은 현금 전체로 밤새 보유).
    내리는 변경·끄기는 확인 없이 이벤트만 남긴다 (오버나잇 끄기는 목록에도 없다 - 일반 설정 변경 이벤트에 남는다).
    뉴스 스탠스를 켜고 끄는 변경(news_enabled)은 끄면 기본 전략으로 돌아갈 뿐이고 켜도 기울기 크기는 위 한도 안이라 여기에 없다
    (일반 설정 변경 이벤트에는 남는다).
    """
    out: List[Tuple[str, str, str, bool]] = []
    for name, label, phrase in (("max_order_amount", "1회 주문 상한", CAP_CONFIRM),
                                ("alloc_max_order_amount", "자산배분 1회 주문 상한", CAP_CONFIRM),
                                ("alloc_budget", "자산배분 예산", BUDGET_CONFIRM),
                                ("overnight_budget", "오버나잇 예산", BUDGET_CONFIRM)):
        a, b = getattr(old, name), getattr(new, name)
        if a != b:
            out.append((name, f"{label} 변경 {a:,}원 → {b:,}원", phrase, b > a))
    for name, label in (("news_tilt_max_pct", "스탠스 기울기 한도"), ("news_sat_each_pct", "위성 종목당 상한"),
                        ("news_sat_max_pct", "위성 합계 상한")):
        a, b = getattr(old, name), getattr(new, name)
        if a != b:
            out.append((name, f"{label} 변경 {a:g} → {b:g}", NEWS_CONFIRM, b > a))
    if new.strategy == "alloc" and old.strategy != "alloc":
        out.append(("strategy", f"전략 변경 → 자산배분 전환 ({old.strategy} → alloc, 다음 시작부터)", ALLOC_CONFIRM, True))
    if new.alloc_signal == "rotation" != old.alloc_signal:
        out.append(("alloc_signal", f"자산배분 시그널 → 추세 순환 ({old.alloc_signal} → rotation, 다음 계획부터 - 늘 100% 투자)",
                    ROTATION_CONFIRM, True))
    if new.overnight_enabled and not old.overnight_enabled:
        out.append(("overnight_enabled", "오버나잇 켜기 (낮 초단타 + 밤 남은 돈 전체로 ETF, 다음 시작부터)", OVERNIGHT_CONFIRM,
                    True))
    return out


@app.put("/api/settings", response_model=SettingsResponse, dependencies=[Depends(require_token)])
async def put_settings(body: SettingsUpdateRequest) -> SettingsResponse:
    """설정 저장·적용 (config/bot_settings.<env>.json)

    계좌 프로필 규칙으로 검증한다(실전은 1회 주문 상한 0 불가, .env MAX_ORDER_AMOUNT 최대치).
    실전에서 상한을 **올릴 때만** 확인 문구 '상한 변경' 이 필요하다(내릴 때는 불필요). 자산배분·오버나잇 예산 인상은
    '예산 변경', 뉴스 스탠스 한도 인상은 '스탠스 한도 변경', 추세 순환(rotation) 전환은 '순환 전환', 오버나잇 켜기는 '오버나잇 켜기'(여러 개는 쉼표).
    상한 변경은 경고 로그와 BOT_STATE 이벤트로 남는다. 운영 중 즉시 반영되는 값은 바로 적용되고,
    관심종목·검토기처럼 세션 시작 시에만 읽는 값이 바뀌면 ``restart_required=True``.

    오류: 400 검증 실패·상한 확인 문구 불일치, 500 설정 파일 저장 실패(잠김 등), 401 토큰.
    """
    c = ctl()
    try:
        new = BotSettings.from_dict(body.model_dump(exclude={"confirm"})).validate_for_profile(profile.current())
    except SettingsError as e:  # 문제 필드는 헤더로 (화면이 그 탭·칸으로 이동)
        raise HTTPException(status_code=400, detail=str(e),
                            headers={"X-Error-Field": e.field} if e.field else None) from e
    old = c.settings
    changes = _guarded_changes(old, new)
    if c.is_real:
        given = {p.strip() for p in (body.confirm or "").split(",") if p.strip()}
        needed = [(f, msg, phrase) for f, msg, phrase, raised in changes if raised]
        missing = [x for x in needed if x[2] not in given]
        if missing:  # 확인 칸은 통째로 다시 입력하므로 이번 저장에 필요한 문구를 모두 알려 준다
            phrases = list(dict.fromkeys(p for _, _, p in needed))
            raise HTTPException(
                status_code=400,
                detail=" / ".join(m for _, m, _ in needed) + " - 확인 문구 " + ", ".join(f"'{p}'" for p in phrases)
                       + " 를 입력하세요" + (" (여러 개는 쉼표로)" if len(phrases) > 1 else ""),
                headers={"X-Error-Field": missing[0][0]},
            )
    for _, msg, _, _ in changes:
        logger.warning("%s (%s)", msg, profile.LABELS[profile.current()])
        BOT_STATE.add_event("system", msg, notify=True)
    try:
        restart = c.update_settings(new)
    except OSError as e:
        logger.error("설정 파일 저장 실패: %s", e)
        raise HTTPException(status_code=500, detail=_public_text(
            f"설정 파일을 저장하지 못했습니다 (파일이 잠겨 있을 수 있음): {e}")) from e
    return SettingsResponse(settings=SettingsModel(**new.to_dict()), restart_required=restart)


@app.get("/api/logs", response_model=LogsResponse, dependencies=[Depends(require_token)])
async def logs(after: int = 0, limit: int = 300) -> LogsResponse:
    """메모리 로그 버퍼에서 새 로그 줄 (증분 폴링)

    Args:
        after: 마지막으로 받은 줄 번호(seq). 서버 재시작으로 번호가 줄었으면 0 부터 다시 준다.
        limit: 최대 줄 수 (1~1000 으로 자름).

    uvicorn.access/httpx 로그는 버퍼에서 제외된다. 토큰 설정 시 401.
    """
    if after > LOG_BUFFER.last_seq:  # 서버가 재시작돼 번호가 처음부터 다시 시작됨
        after = 0
    lines = LOG_BUFFER.since(after, min(max(limit, 1), 1000))
    return LogsResponse(lines=_public(lines), last_seq=lines[-1]["seq"] if lines else after)


@app.get("/api/reviews", response_model=ReviewsResponse, dependencies=[Depends(require_token)])
async def reviews(limit: int = 50) -> ReviewsResponse:
    """AI 검토기 최근 판단 기록 (최신순)

    REVIEW_LOG_PATH(JSONL)의 끝 부분만 asyncio.to_thread 로 읽는다. 깨진 줄·null 은 건너뛰고,
    경로가 폴더이거나 잠겨 있으면 빈 목록을 돌려준다(경고 로그).

    Args:
        limit: 최대 건수 (1~500 으로 자름).

    토큰 설정 시 401.
    """
    path = Path(bot.REVIEW_LOG_PATH)
    if not path.is_absolute():
        path = Path(__file__).resolve().parents[1] / path
    try:
        lines = await asyncio.to_thread(_tail_lines, path, max(1, min(limit, 500)))
    except OSError as e:  # 경로가 폴더이거나 잠겨 있음
        logger.warning("검토 기록을 읽지 못했습니다 (%s): %s", path, e)
        lines = []
    items = []
    for line in reversed(lines):
        rec = parse_jsonl_line(line)
        if rec is None:
            continue
        ctx, d = rec.get("context") or {}, rec.get("decision") or {}
        items.append({
            "ts": rec.get("ts"), "code": ctx.get("stock_code"), "name": ctx.get("stock_name"),
            "price": ctx.get("price"), "rsi": ctx.get("rsi14"), "approved": d.get("approved"),
            "confidence": d.get("confidence"), "source": d.get("source"),
            "reasons": d.get("reasons", []),
        })
    return ReviewsResponse(items=items)


def _tail_lines(path: Path, n: int, block: int = 64 * 1024) -> List[str]:
    """파일 끝 n 줄 (파일 전체를 읽지 않음). 없으면 빈 목록

    블로킹 파일 I/O 이므로 이벤트 루프에서는 asyncio.to_thread 로 부른다.

    Args:
        path: 읽을 파일.
        n: 돌려줄 최대 줄 수.
        block: 끝에서부터 거슬러 읽는 단위(바이트).

    Returns:
        UTF-8(깨진 바이트는 대체 문자)로 디코드한 마지막 n 줄.

    Raises:
        OSError: 경로가 폴더이거나 읽을 수 없을 때.
    """
    if not path.exists():
        return []
    with path.open("rb") as f:
        f.seek(0, 2)
        end = pos = f.tell()
        data = b""
        while pos > 0 and data.count(b"\n") <= n:
            pos = max(0, pos - block)
            f.seek(pos)
            data = f.read(end - pos)
    return data.decode("utf-8", errors="replace").splitlines()[-n:]


@app.get("/api/log-summary", response_model=LogSummaryResponse, dependencies=[Depends(require_token)])
async def log_summary(days: int = 1) -> LogSummaryResponse:
    """로그 파일 분석 요약 (오류 유형·API 실패·이벤트·조치 제안)

    logs/<env>/ 의 bot/errors/events JSONL 을 증분 집계한다(asyncio.to_thread). 파일을 쓰지 않는다.

    Args:
        days: 오늘부터 거슬러 올라갈 일수 (1~90 으로 자름).

    토큰 설정 시 401.
    """
    r = await asyncio.to_thread(analyze, None, max(1, min(days, 90)))
    return LogSummaryResponse(**_public(r))  # 로그 폴더·스택 트레이스의 이 PC 경로는 줄인다


@app.get("/api/shadow", response_model=ShadowResponse, dependencies=[Depends(require_token)])
async def shadow(days: int = 1) -> ShadowResponse:
    """섀도(가상) 매매 비교: 현재 설정·프리셋별 가상 손익과 실제 체결

    logs/<env>/shadow-날짜.jsonl 과 events 파일의 초단타 매도를 집계한다(asyncio.to_thread, 파일을 쓰지 않음).
    가상 체결은 매수 매도1·매도 매수1 가정이며 짝 종목·주문 상한 등 계좌 안전장치는 반영하지 않는다.

    Args:
        days: 오늘부터 거슬러 올라갈 일수 (1~90 으로 자름).

    토큰 설정 시 401.
    """
    r = await asyncio.to_thread(shadow_summary, None, max(1, min(days, 90)))
    return ShadowResponse(**r)


@app.post("/api/log-report", response_model=LogReportResponse, dependencies=[Depends(require_token)])
async def log_report(days: int = 1) -> LogReportResponse:
    """분석 보고서를 logs/<계좌>/reports/ 에 저장하고 저장한 마크다운을 돌려준다

    분석과 파일 저장은 asyncio.to_thread 로 실행하며, 한 번 분석한 결과로 보고서를 쓴다. 응답 마크다운은 이 요청이 저장한
    본문 그대로(하루 보고서면 자산배분·오버나잇 절 포함)이고 이 PC 경로만 줄인다.

    Args:
        days: 오늘부터 거슬러 올라갈 일수 (1~90 으로 자름).

    오류: 500 보고서 파일 저장 실패, 401 토큰.
    """
    days = max(1, min(days, 90))
    r = await asyncio.to_thread(analyze, None, days, None, 15, True)
    try:
        path, text = await asyncio.to_thread(write_report_text, None, days, None, r)
    except OSError as e:
        raise HTTPException(status_code=500, detail=_public_text(f"보고서 파일을 저장하지 못했습니다: {e}")) from e
    # 저장한 파일은 그대로 두고, 응답(내려받는 보고서 - 같은 파일 이름)에서만 이 PC 경로를 줄인다 - 남에게 넘기는 파일이라.
    # 예전엔 render_markdown 을 다시 불러 하루 보고서 끝 절이 빠졌다(2026-11-20 코드 리뷰). 파일을 다시 읽지도 않는다 -
    # 그사이 다른 저장(세션 종료 보고서·analyze_logs)이 덮어쓰거나 쓰는 중일 수 있다(2026-11-20 검증)
    return LogReportResponse(path=_public_text(str(path)), markdown=_public_text(text))


# =============================================================================
# 정적 UI
# =============================================================================

@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    """정적 UI 첫 화면 (static/index.html, OpenAPI 스키마에서 제외)"""
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
