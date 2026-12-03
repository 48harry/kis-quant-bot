"""
로그 분석 (에러 피드백 루프)

logs/*.jsonl 을 읽어 다음을 집계하고 마크다운 보고서로 만든다.
- 오류 유형별 묶음: 메시지의 숫자·코드를 정규화한 지문(fingerprint)으로 그룹핑, 횟수·처음/마지막 시각·샘플·스택
- KIS API 실패: 엔드포인트별 초당 호출 초과(EGW00201) / 재시도 소진(초당 호출 초과로 끝까지 실패) /
  요청 실패(타임아웃 등) / HTTP 오류,
  원장 한도(EGW00215) 첫 거부의 직전 원장 호출 (다른 원장 호출과 겹쳤는지)
- 봇 이벤트: 주문 성공·실패, 검토 승인·거절, 킬 스위치, 세션
- 시세 수집 상태(보고서용): 종목별 틱 간격·공백, 호가 조회 EGW00201 거부율, 네트워크 끊김 후보 (ticks·errors)
- 다음 조치 제안: 위 수치에서 규칙 기반으로 생성

사용: scripts/analyze_logs.py, 대시보드 /api/log-summary, 세션 종료 시 자동 보고서.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from collections import Counter, OrderedDict, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import IO, Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

from strategy_builder.envutil import env_float

from .logfiles import open_text, resolve_log_dir
from .session_watch import POWER_AC_MSG, POWER_BATTERY_MSG

logger = logging.getLogger(__name__)

# kis_auth._url_fetch·_NetState 의 로그 문구 (문구를 바꾸면 여기도 함께 바꿀 것)
_RE_RATE = re.compile(r"EGW002\d\d\)?\s+(?P<url>/uapi/\S+)")  # EGW00201(게이트웨이)·EGW00215(원장)
# 한 건: "KIS 요청 실패 <경로> | <예외> (<원인>): ..."  / 끊긴 동안 요약: "KIS 요청 실패 <경로> | <예외> ×N (<원인>, 최근 S초)"
_RE_REQ_FAIL = re.compile(r"KIS 요청 실패 (?P<url>/uapi/\S+) \| (?P<exc>\w+)(?: ×(?P<n>\d+))?(?: \((?P<cause>[a-z_]+)[,)])?")
# "KIS HTTP <상태> <경로> | <본문>". 초당 호출 초과로 재시도를 다 쓴 요청도 이 줄(HTTP 500 + 본문 EGW002xx)로 끝난다
_RE_HTTP = re.compile(r"KIS HTTP (?P<status>\d{3}) (?P<url>/uapi/\S+)(?: \| .*?(?P<rate>EGW002\d\d))?")
# 원장 한도 첫 재시도 경고 끝의 진단 문구 (kis_auth._ledger_trace): "… 재시도 1/3 | 직전 원장 호출 <경로 끝> X초 전 (3초 안 N건)"
# 또는 "| 직전 원장 호출 없음". 첫 시도만 센다 - 재시도는 같은 요청의 앞 시도가 창 안에 들어와 N 이 늘 1 이상이다
_RE_LEDGER_TRACE = re.compile(r"\(EGW00215\) \S+ - [\d.]+s 후 재시도 1/\d+ \| 직전 원장 호출 "
                              r"(?:없음|(?P<path>[^\s(]+)(?:\([^)]*\))? [\d.]+초 전 \([\d.]+초 안 (?P<n>\d+)건\))")
_LEDGER_TRACE_SEC = 3  # kis_auth._LEDGER_TRACE_SEC 와 같다 (제안·보고서 문구용)
# 첫 거부의 이 비율 이상이 '직전 창 안 다른 원장 호출 없음' 이면 호출 간격이 아니라 KIS 쪽 제한으로 본다 (2026-10-22: 141/141)
LEDGER_IDLE_RATIO = 0.8
# PC 쪽(인터넷 끊김·노트북 대기) 원인 - 이게 대부분이면 서버가 아니라 PC 를 보라고 제안한다
_PC_SIDE_CAUSES = ("dns", "refused", "connect_timeout")

# 독립된 숫자만 치환한다. EGW00201·APBK0013 같은 오류 코드(영숫자 토큰)는 원인 식별에 필요하므로 보존
_RE_NUM = re.compile(r"(?<![A-Za-z0-9_/])[-+]?\d[\d,\.]*(?:[a-z]{1,3}\b|%)?")  # "1.0s", "3%" 등 단위 포함
_RE_QUOTED = re.compile(r"'[^']{1,80}'|\"[^\"]{1,80}\"")


def fingerprint(logger: str, msg: str) -> str:
    """같은 원인의 오류를 묶기 위한 지문: 숫자·따옴표 안 값을 치환하고 첫 줄 120자만 사용

    영숫자 오류코드(EGW00201 등), `HTTP 3자리` 상태코드, /uapi/ 경로는 원인 식별에 필요해 보존한다.

    Args:
        logger: 로거 이름 (지문 앞에 붙는다).
        msg: 로그 메시지.

    Returns:
        "logger: 정규화한 첫 줄" 문자열.
    """
    first = (msg or "").splitlines()[0] if msg else ""
    urls = re.findall(r"/uapi/[\w\-/]+", first)
    text = re.sub(r"/uapi/[\w\-/]+", "\x00", first)
    text = _RE_QUOTED.sub("'…'", text)
    text = re.sub(r"\bHTTP (\d{3})\b", r"HTTP_\1", text)  # 401·500 등 상태코드는 원인이 달라 보존
    text = _RE_NUM.sub("#", text)
    text = text.replace("HTTP_", "HTTP ")
    for u in urls:
        text = text.replace("\x00", u, 1)
    return f"{logger}: {text.strip()[:120]}"


def _dates(end: date, days: int) -> List[date]:
    """end 를 마지막으로 하는 days 일의 날짜 목록 (오래된 순)."""
    return [end - timedelta(days=i) for i in range(days - 1, -1, -1)]


def iter_jsonl(paths: Iterable[Path]) -> Iterator[Dict[str, Any]]:
    """JSONL 레코드(객체만). 잘린 줄·객체가 아닌 줄은 건너뛴다

    Args:
        paths: 읽을 파일들 (없는 파일은 건너뜀).

    Yields:
        레코드 dict (파일 순서·줄 순서대로).
    """
    for p in paths:
        if not p.exists():
            continue
        with p.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                rec = _parse_line(line)
                if rec is not None:
                    yield rec


def parse_jsonl_line(line: str) -> Optional[Dict[str, Any]]:
    """JSONL 한 줄 → dict. 빈 줄·잘린 줄·객체가 아닌 값은 None (로그·검토 기록·틱 파일 공용)"""
    return _parse_line(line)


def _parse_line(line: str) -> Optional[Dict[str, Any]]:
    """parse_jsonl_line 의 구현 (빈 줄·JSON 오류·객체가 아닌 값은 None)."""
    line = line.strip()
    if not line:
        return None
    try:
        rec = json.loads(line)
    except json.JSONDecodeError:
        return None  # 강제 종료로 잘린 마지막 줄 등
    return rec if isinstance(rec, dict) else None


# =============================================================================
# 파일별 증분 집계 캐시
#   대시보드가 30초마다 요약을 요청한다. 매번 전체 파일을 다시 파싱하면 로그가 커질수록(초당 호출 초과가 몰린 날
#   등) 수 초씩 걸리고 GIL 을 잡아 틱 처리까지 늦춘다. 파일마다 읽은 위치(offset)와 부분 집계를 기억해 두고
#   새로 붙은 줄만 읽는다. 파일이 줄었거나(교체) 수정 시각이 과거로 가면 처음부터 다시 읽는다.
# =============================================================================

_RE_LEVEL = re.compile(r'"level":\s*"(\w+)"')
_CACHE_MAX = 400  # 파일 수 (3종 × 90일 보다 넉넉히)


class _FileAgg:
    """파일 하나의 부분 집계와 읽은 위치 (offset). 새로 붙은 줄만 이어서 반영한다."""

    __slots__ = ("offset", "size", "levels", "groups", "api", "events", "reviews", "fail_samples", "ledger_trace")

    def __init__(self) -> None:
        """빈 집계 (offset 0 에서 시작)."""
        self.offset = 0
        self.size = 0
        self.levels: Counter = Counter()
        self.groups: Dict[str, Dict[str, Any]] = {}
        self.api: Dict[str, Counter] = defaultdict(Counter)
        self.events: Counter = Counter()
        self.reviews: Dict[str, Counter] = defaultdict(Counter)
        self.fail_samples: List[str] = []
        self.ledger_trace: Counter = Counter()  # 원장 한도 첫 거부: "idle" / "busy:<직전 원장 호출 경로 끝>"


_cache: "OrderedDict[str, _FileAgg]" = OrderedDict()
_cache_lock = threading.Lock()


def _feed_bot(agg: _FileAgg, line: str) -> None:
    """bot 파일 한 줄: 로그 수준만 센다."""
    m = _RE_LEVEL.search(line)  # 레벨만 세므로 JSON 파싱 없이 (약 4배 빠름)
    if m:
        agg.levels[m.group(1)] += 1


def _feed_error(agg: _FileAgg, line: str) -> None:
    """errors 파일 한 줄: 지문별 오류 묶음과 KIS 엔드포인트별 실패(초당 초과·요청 실패·HTTP)를 센다."""
    rec = _parse_line(line)
    if rec is None:
        return
    msg = str(rec.get("msg", ""))
    fp = fingerprint(str(rec.get("logger", "?")), msg)
    g = agg.groups.get(fp)
    if g is None:
        g = agg.groups[fp] = {
            "fingerprint": fp, "level": rec.get("level"), "logger": rec.get("logger"),
            "count": 0, "first": rec.get("ts"), "last": rec.get("ts"), "sample": msg[:500],
            "where": f"{rec.get('module')}.{rec.get('func')}:{rec.get('line')}",
            "exc_type": rec.get("exc_type"), "exc": (rec.get("exc") or "")[-3000:] or None,
        }
    g["count"] += 1
    g["last"] = rec.get("ts")
    if rec.get("level") in ("ERROR", "CRITICAL") and g["level"] == "WARNING":
        g["level"] = rec.get("level")
    if m := _RE_RATE.search(msg):
        agg.api[m.group("url")]["rate_limited"] += 1
        if t := _RE_LEDGER_TRACE.search(msg):
            agg.ledger_trace["busy:" + t.group("path") if t.group("n") not in (None, "0") else "idle"] += 1
    elif m := _RE_REQ_FAIL.search(msg):
        n = int(m.group("n") or 1)
        agg.api[m.group("url")][f"request_failed:{m.group('exc')}"] += n
        if m.group("cause"):
            agg.api[m.group("url")][f"cause:{m.group('cause')}"] += n
    elif m := _RE_HTTP.search(msg):  # 재시도 소진은 HTTP 오류(토큰·앱키·요청 형식)와 고칠 곳이 달라 따로 센다
        agg.api[m.group("url")]["rate_exhausted" if m.group("rate") else f"http_{m.group('status')}"] += 1


def _feed_event(agg: _FileAgg, line: str) -> None:
    """events 파일 한 줄: 주문 성공·실패(샘플 5건), 검토기별 승인·거절, 킬 스위치, 세션, 봇 오류를 센다."""
    e = _parse_line(line)
    if e is None:
        return
    kind = e.get("kind")
    message = str(e.get("message", ""))
    if kind == "order":
        ok = bool(e.get("ok"))
        agg.events["orders_ok" if ok else "orders_failed"] += 1
        if not ok and len(agg.fail_samples) < 5:
            agg.fail_samples.append(f"{e.get('ts')} {message}")
    elif kind == "review":
        src = message.split("[", 1)[-1].split("]", 1)[0] if "[" in message else "?"
        agg.reviews[src]["approved" if e.get("approved") else "rejected"] += 1
    elif kind == "kill_switch":
        agg.events["kill_switch"] += 1
    elif kind == "system" and "세션 시작" in message:
        agg.events["sessions"] += 1
    elif kind == "error":
        agg.events["bot_errors"] += 1


_FEEDERS = {"bot": _feed_bot, "errors": _feed_error, "events": _feed_event}


def _file_agg(path: Path, kind: str) -> Optional[_FileAgg]:
    """파일의 집계 (새로 붙은 줄만 읽어 갱신). 파일이 없으면 None

    파일 크기가 줄었으면(교체) 처음부터 다시 읽는다. 줄바꿈 없는 마지막 줄은 완전한 JSON 일 때만 센다
    (쓰는 중인 줄은 다음 호출에서 읽는다). 캐시는 최근 _CACHE_MAX 개 파일만 유지한다.

    Args:
        path: 로그 파일 경로.
        kind: "bot" / "errors" / "events" (집계 방식 선택).

    Returns:
        누적 집계 (캐시 객체 자체이므로 호출자는 바꾸지 말 것), 파일이 없으면 None.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return None
    key = f"{kind}:{path}"
    with _cache_lock:
        agg = _cache.get(key)
        if agg is None or size < agg.size:  # 처음이거나 파일이 교체됨
            agg = _FileAgg()
        _cache[key] = agg
        _cache.move_to_end(key)
        while len(_cache) > _CACHE_MAX:
            _cache.popitem(last=False)
        if size == agg.offset:
            return agg
        feed = _FEEDERS[kind]
        try:
            with path.open("rb") as f:
                f.seek(agg.offset)
                chunk = f.read(size - agg.offset)
        except OSError:
            return agg
        cut = chunk.rfind(b"\n") + 1
        tail = chunk[cut:]
        if tail.strip() and _parse_line(tail.decode("utf-8", errors="replace")) is not None:
            cut = len(chunk)  # 줄바꿈 없이 끝난 완전한 줄(강제 종료 등)도 센다. 쓰는 중인 줄이면 다음에 읽는다
        for line in chunk[:cut].decode("utf-8", errors="replace").splitlines():
            feed(agg, line)
        agg.offset += cut
        agg.size = size
        return agg


def clear_cache() -> None:
    """증분 집계 캐시를 비운다 (테스트·전체 재분석용)."""
    with _cache_lock:
        _cache.clear()


# =============================================================================
# 시세 수집 상태 (ticks·errors)
#   호가 폴링이 목표 주기(POLL_INTERVAL_SEC)대로 돌았는지 본다. 틱 파일은 실전 하루 수십 MB 라 한 줄씩 읽고,
#   간격은 0.01초 칸 히스토그램으로 모아 중앙값을 낸다(간격 목록을 메모리에 두지 않음). 증분 캐시는 쓰지 않는다
#   (보고서용 - 대시보드 30초 폴링 요약에서는 부르지 않는다).
# =============================================================================

_QUOTE_PATH = "inquire-asking-price-exp-ccn"  # 호가 폴링이 부르는 조회
_LEDGER_PATH = "/uapi/domestic-stock/v1/trading/"  # 계좌(원장) 계열 - kis_auth._LEDGER_PREFIX 와 같다
# kis_auth._url_fetch 의 재시도 경고 "KIS 초당 호출 초과(EGW00201) <경로> - 1.0s 후 재시도 1/3" (문구를 바꾸면 함께)
_RE_RATE_RETRY = re.compile(r"초당 호출 초과\(EGW00201\) (?P<url>/uapi/\S+) - [\d.]+s 후 재시도")
FEED_GAP_SEC = 3.0          # 이 이상이면 공백으로 센다
FEED_OUTAGE_SEC = 30.0      # 모든 종목이 이보다 오래 멈추면 네트워크 끊김 후보
FEED_OFF_HOURS_SEC = 600.0  # 이보다 긴 간격은 그사이 세션이 멈췄으면(세션 시작·종료 이벤트) 세션 밖으로 보고 제외
FEED_REJECT_WARN = 0.05     # 호가 조회 거부율 경고 기준
FEED_SLOW_RATIO = 1.5       # 틱 간격 중앙값이 POLL_INTERVAL_SEC 의 이 배수를 넘으면 경고
_FEED_BUCKET = 0.01         # 간격 히스토그램 칸 (초)
_FEED_OUTAGE_LIST_MAX = 50
# main.run_session 의 세션 이벤트 "세션 시작 (실전)"·"세션 종료 (stopped)" (문구를 바꾸면 함께) - 괄호까지 봐서
# "세션 시작 잔고 확인 실패 …" 는 뺀다
_SESSION_MARKS = ("세션 시작 (", "세션 종료 (")


class _CodeFeed:
    """종목 하나의 틱 간격 집계 (마지막 시각·간격 히스토그램·공백)."""

    __slots__ = ("ticks", "last", "last_ts", "hist", "gaps", "gap_sec", "max_gap", "max_gap_at", "off_hours")

    def __init__(self) -> None:
        """빈 집계."""
        self.ticks = 0
        self.last: Optional[datetime] = None
        self.last_ts = ""
        self.hist: Counter = Counter()
        self.gaps = 0
        self.gap_sec = 0.0
        self.max_gap = 0.0
        self.max_gap_at: Optional[str] = None
        self.off_hours = 0


def _hist_median(hist: Counter) -> Optional[float]:
    """0.01초 칸 히스토그램의 중앙값 (초, 짝수 개면 가운데 둘의 평균). 비었으면 None."""
    n = sum(hist.values())
    if not n:
        return None
    want = {(n - 1) // 2, n // 2}  # 가운데 순번 (홀수 개면 하나)
    mids: List[int] = []
    seen = 0
    for k in sorted(hist):
        mids += [k for i in want if seen <= i < seen + hist[k]]
        seen += hist[k]
    return round(sum(mids) / len(mids) * _FEED_BUCKET, 3)


def _parse_ts(ts: Any) -> Optional[datetime]:
    """ISO 시각 문자열 → datetime. 형식이 틀리면 None."""
    try:
        return datetime.fromisoformat(str(ts))
    except ValueError:
        return None


class _FeedScan:
    """feed_summary 가 날짜 파일을 차례로 흘려 넣는 누적 상태 (종목별 간격·시간대별 건수·끊김 후보)."""

    def __init__(self) -> None:
        """빈 상태."""
        self.codes: Dict[str, _CodeFeed] = {}
        self.hour_ticks: Counter = Counter()
        self.hour_rejects: Counter = Counter()
        self.outages: List[Dict[str, Any]] = []
        self.outages_total = 0
        self.tick_files = 0
        self.rejects = 0
        self.battery: List[Tuple[datetime, datetime]] = []  # 배터리로 돈 구간 (전원 이벤트, feed_events)
        self.battery_switches = 0
        self.outages_on_battery = 0
        self.outage_max: Optional[Dict[str, Any]] = None  # 가장 긴 끊김 후보 (목록이 잘려도 남는다)
        self.sessions: Dict[date, List[datetime]] = {}  # 날짜별 세션 시작·종료 시각 (feed_events)

    def on_battery(self, t: datetime) -> bool:
        """t 가 배터리로 돈 구간 안인지."""
        return any(s <= t <= e for s, e in self.battery)

    def stopped_between(self, a: datetime, b: datetime) -> bool:
        """a~b 사이에 봇이 멈췄었는지 - 그사이 세션 시작·종료 이벤트가 있었으면 True.

        그날 세션 기록이 없으면(events 파일 없음) 가를 수 없어 True (긴 간격을 모두 장 밖으로 보던 예전 규칙).
        2026-10-27 실전: 봇이 돌던 중의 61분 Wi-Fi 끊김을 예전 규칙이 장 밖으로 빼서 끊김 목록·제안에서 사라졌다.
        """
        marks = self.sessions.get(a.date())
        return marks is None or any(a <= m <= b for m in marks)

    def feed_events(self, f: IO[str]) -> None:
        """하루치 events 파일: 세션 시작·종료 시각과 배터리로 돈 구간을 모은다.

        배터리로 돈 구간 = 배터리 이벤트 ~ 충전기 연결·세션 종료 (끝이 없으면 그날 마지막 이벤트).
        같은 날 틱보다 먼저 읽는다 (끊김 후보가 배터리일 때였는지, 긴 간격이 봇이 멈춘 때인지 틱을 읽으며 가른다).
        """
        start: Optional[datetime] = None
        last: Optional[datetime] = None
        for line in f:
            rec = _parse_line(line)
            t = _parse_ts(rec.get("ts")) if rec else None
            if t is None:
                continue
            last = t
            msg = str(rec.get("message", ""))
            if msg.startswith(_SESSION_MARKS):
                self.sessions.setdefault(t.date(), []).append(t)
            if msg.startswith(POWER_BATTERY_MSG):
                if start is None:
                    start = t
                    self.battery_switches += 1
            elif start is not None and (msg.startswith(POWER_AC_MSG) or msg.startswith("세션 종료")):
                self.battery.append((start, t))
                start = None
        if start is not None and last is not None:
            self.battery.append((start, last))

    @staticmethod
    def read(path: Path, feed: Callable[[IO[str]], None]) -> None:
        """path 를 열어(.gz 도) feed 에 넘긴다. 파일이 없거나 열 수 없으면 건너뛴다."""
        try:
            f = open_text(path)
        except OSError:
            return
        with f:
            feed(f)

    def feed_ticks(self, f: IO[str]) -> None:
        """하루치 틱 파일: 종목별 간격·공백과 전체 종목이 함께 멈춘 구간(끊김 후보)을 센다."""
        self.tick_files += 1
        for c in self.codes.values():  # 날짜를 넘겨 간격을 잇지 않는다
            c.last = None
        any_last: Optional[datetime] = None
        any_last_ts = ""
        for line in f:
            rec = _parse_line(line)
            if rec is None or not rec.get("code"):
                continue
            ts = str(rec.get("ts", ""))
            t = _parse_ts(ts)
            if t is None:
                continue
            c = self.codes.setdefault(str(rec["code"]), _CodeFeed())
            c.ticks += 1
            self.hour_ticks[ts[11:13]] += 1
            if any_last is None or t > any_last:  # 스레드가 쓰는 순서가 조금 뒤섞여도 앞으로만 간다
                gap = (t - any_last).total_seconds() if any_last is not None else 0.0
                if gap > FEED_OUTAGE_SEC and (gap <= FEED_OFF_HOURS_SEC or not self.stopped_between(any_last, t)):
                    self.outages_total += 1
                    battery = self.on_battery(any_last)
                    self.outages_on_battery += battery
                    o = {"start": any_last_ts, "end": ts, "sec": round(gap, 1), "on_battery": battery}
                    if len(self.outages) < _FEED_OUTAGE_LIST_MAX:
                        self.outages.append(o)
                    if self.outage_max is None or o["sec"] > self.outage_max["sec"]:
                        self.outage_max = o
                any_last, any_last_ts = t, ts
            if c.last is not None:
                dt = (t - c.last).total_seconds()
                if dt < 0:  # 순서가 뒤바뀐 줄은 간격으로 세지 않는다
                    continue
                if dt > FEED_OFF_HOURS_SEC and self.stopped_between(c.last, t):
                    c.off_hours += 1
                else:
                    c.hist[round(dt / _FEED_BUCKET)] += 1
                    if dt >= FEED_GAP_SEC:
                        c.gaps += 1
                        c.gap_sec += dt
                        if dt > c.max_gap:
                            c.max_gap, c.max_gap_at = dt, c.last_ts
            c.last, c.last_ts = t, ts

    def feed_errors(self, f: IO[str]) -> None:
        """하루치 errors 파일: 호가 조회 EGW00201 재시도 경고를 시간대별로 센다."""
        for line in f:
            if _QUOTE_PATH not in line or "EGW00201" not in line:  # 대부분의 줄은 파싱하지 않는다
                continue
            rec = _parse_line(line)
            m = _RE_RATE_RETRY.search(str(rec.get("msg", ""))) if rec else None
            if m and _QUOTE_PATH in m.group("url"):
                self.rejects += 1
                self.hour_rejects[str(rec.get("ts", ""))[11:13]] += 1


def feed_summary(log_dir: Optional[str | Path] = None, days: int = 1, end: Optional[date] = None,
                 poll_interval: Optional[float] = None) -> Dict[str, Any]:
    """틱 기록·오류 로그로 시세 수집 상태를 집계한다 (파일을 한 줄씩 읽음, .jsonl.gz 도 읽음).

    - 종목별 틱 수, 틱 간격 중앙값, FEED_GAP_SEC 이상 공백의 횟수·합계, 최장 공백.
      FEED_OFF_HOURS_SEC 를 넘는 간격 중 그사이 세션이 멈춘 것(세션 시작·종료 이벤트, 그날 세션 기록이 없으면 모두)은
      세션 밖으로 보고 간격·공백에서 빼고 `off_hours` 로만 센다. 날짜가 바뀌면 이어 보지 않는다.
    - 호가 조회(`inquire-asking-price-exp-ccn`) EGW00201 재시도 경고 수와 거부율 = 경고 ÷ (성공 틱 + 경고), 시간대별.
    - 모든 종목의 틱이 FEED_OUTAGE_SEC 넘게 끊긴 구간(네트워크 끊김 후보, 세션 밖 간격 제외)과 그때 배터리였는지.
    - 배터리로 돈 횟수·시간 (events 의 전원 이벤트 - session_watch.watch_power, 2026-10-23 부터 기록).

    Args:
        log_dir: 로그 폴더 (None 이면 resolve_log_dir 규칙).
        days: 분석 일수 (1 미만이면 1).
        end: 마지막 날짜 (None 이면 오늘).
        poll_interval: 목표 폴링 주기(초). None 이면 환경변수 `POLL_INTERVAL_SEC`(기본 1초, main.py 와 같은 범위).

    Returns:
        poll_interval·tick_files·ticks·median_interval·codes(종목별)·quote_rejects·reject_rate(틱이 없으면 None)·
        by_hour(시간대별 틱·거부)·outages(최대 _FEED_OUTAGE_LIST_MAX 건, on_battery 포함)·outages_total·
        outage_max(가장 긴 끊김 후보, 없으면 None)·
        battery(switches 배터리로 바뀐 횟수·sec 배터리로 돈 초·outages 배터리일 때 시작한 끊김 후보 수).
    """
    root = resolve_log_dir(log_dir)
    ds = _dates(end or date.today(), max(1, days))
    if poll_interval is None:
        poll_interval = env_float("POLL_INTERVAL_SEC", 1.0, 0.2, 10.0)
    scan = _FeedScan()
    for d in ds:
        scan.read(root / f"events-{d.isoformat()}.jsonl", scan.feed_events)
        scan.read(root / f"ticks-{d.isoformat()}.jsonl", scan.feed_ticks)
        scan.read(root / f"errors-{d.isoformat()}.jsonl", scan.feed_errors)

    total_hist: Counter = Counter()
    rows = []
    for code in sorted(scan.codes):
        c = scan.codes[code]
        total_hist.update(c.hist)
        rows.append({"code": code, "ticks": c.ticks, "median_interval": _hist_median(c.hist), "gaps": c.gaps,
                     "gap_sec": round(c.gap_sec, 1), "max_gap": round(c.max_gap, 1), "max_gap_at": c.max_gap_at,
                     "off_hours": c.off_hours})
    ticks = sum(c.ticks for c in scan.codes.values())
    rejects = scan.rejects
    return {
        "poll_interval": poll_interval,
        "tick_files": scan.tick_files,
        "ticks": ticks,
        "median_interval": _hist_median(total_hist),
        "codes": rows,
        "quote_rejects": rejects,
        # 틱이 없으면 None - 폴링 없는 계좌(자산배분)의 재조정 호가 조회 재시도 1건이 '거부율 100%' 가 됐다(2026-11-19)
        "reject_rate": rejects / (ticks + rejects) if ticks else None,
        "by_hour": [{"hour": h, "ticks": scan.hour_ticks[h], "rejects": scan.hour_rejects[h]}
                    for h in sorted(set(scan.hour_ticks) | set(scan.hour_rejects))],
        "outages": scan.outages,
        "outages_total": scan.outages_total,
        "outage_max": scan.outage_max,
        "battery": {"switches": scan.battery_switches,
                    "sec": round(sum((e - s).total_seconds() for s, e in scan.battery)),
                    "outages": scan.outages_on_battery},
    }


_INTERVAL_VARS = {"real": "`KIS_MIN_INTERVAL_REAL`(기본 0.05초)", "demo": "`KIS_MIN_INTERVAL_DEMO`(기본 0.5초)"}
_INTERVAL_VAR_ANY = "`KIS_MIN_INTERVAL_REAL`/`KIS_MIN_INTERVAL_DEMO`"


def _interval_var(log_dir: str) -> str:
    """로그 폴더 이름(logs/<env>)으로 늘릴 호출 간격 변수를 고른다 - 계좌를 모르면 둘 다.

    예전엔 실전 보고서에도 모의 변수만 권했다(2026-10-19 실전 보고서).
    """
    return _INTERVAL_VARS.get(Path(log_dir).name, _INTERVAL_VAR_ANY)


def _feed_suggestions(fd: Dict[str, Any], interval_var: str = _INTERVAL_VAR_ANY, multi_day: bool = False) -> List[str]:
    """시세 수집 상태 → 조치 제안 (거부율·틱 간격·네트워크 끊김 후보와 가장 긴 끊김).

    Args:
        fd: feed_summary 결과.
        interval_var: 거부율이 높을 때 늘리라고 할 `.env` 변수 표기 (`_interval_var`).
        multi_day: True 면 가장 긴 끊김 시각에 날짜(월-일)도 붙인다.

    Returns:
        제안 문장 목록 (없으면 빈 목록).
    """
    out: List[str] = []
    rate = fd["reject_rate"]
    if rate is not None and rate >= FEED_REJECT_WARN:
        out.append(f"🟠 호가 조회 초당 호출 초과(EGW00201) 거부율 {rate:.1%} (재시도 {fd['quote_rejects']}건) - "
                   f"`.env` 의 {interval_var} 를 늘려 호출 간격에 여유를 두세요 "
                   "(시세 수집 상태의 시간대별 표 참고).")
    med, poll = fd["median_interval"], fd["poll_interval"]
    if med is not None and med > poll * FEED_SLOW_RATIO:
        out.append(f"🟡 틱 간격 중앙값 {med:.2f}초가 `POLL_INTERVAL_SEC`({poll:g}초)의 {FEED_SLOW_RATIO:g}배를 넘습니다 - "
                   "관심종목 수와 폴링 간격을 점검하세요 (종목 수 ÷ 간격이 초당 호출 한도 안인지).")
    if fd["outages_total"]:
        top = fd["outage_max"]  # 끊김 후보가 있으면 늘 있다
        sec = top["sec"]
        took = f"{int(sec // 60)}분 {int(sec % 60)}초" if sec >= 60 else f"{sec:g}초"
        at = top["start"][5:19].replace("T", " ") if multi_day else top["start"][11:19]
        out.append(f"🟡 {FEED_OUTAGE_SEC:g}초 넘는 시세 공백 {fd['outages_total']}번 (네트워크 끊김 후보, 최장 {took} {at}부터"
                   f"{' · 배터리' if top['on_battery'] else ''}) - "
                   "시세 수집 상태의 시각 목록을 KIS 요청 실패·PC 절전 시각과 대조하세요.")
    batt = fd.get("battery") or {}
    if batt.get("switches"):
        out.append(f"🟡 장중 배터리로 {batt['switches']}번 바뀜 (합계 {batt['sec'] / 60:.0f}분, {FEED_OUTAGE_SEC:g}초 넘는 "
                   f"시세 공백 {fd['outages_total']}번 중 {batt['outages']}번이 배터리일 때) - 장중에는 충전기를 연결해 "
                   "두세요 (배터리일 때 Wi-Fi 가 자주 끊깁니다, USER_GUIDE 4장).")
    return out


def render_feed_markdown(fd: Dict[str, Any], multi_day: bool = False) -> List[str]:
    """feed_summary 결과 → 보고서의 '시세 수집 상태' 절 (마크다운 줄 목록).

    Args:
        fd: feed_summary 결과.
        multi_day: True 면 시각에 날짜(월-일)도 표시한다.

    Returns:
        절 제목부터 끝까지의 줄들 (앞에 빈 줄 포함).
    """
    def when(ts: Optional[str]) -> str:
        """틱 시각 → 표시용 (하루면 시:분:초, 여러 날이면 월-일 시:분:초)."""
        if not ts:
            return "-"
        return ts[5:19].replace("T", " ") if multi_day else ts[11:19]

    lines = ["", "## 시세 수집 상태", ""]
    if not fd["ticks"]:  # 폴링이 없던 날(자산배분 등) - 호가 조회 거부는 건수만 (KIS API 실패 표에도 있다)
        rej = fd["quote_rejects"]
        lines.append("틱 기록 없음 (ticks-날짜.jsonl)"
                     + (f" · 호가 조회 초당 호출 초과 {rej}건 - 틱이 없어 거부율은 내지 않음" if rej else ""))
        return lines
    rate = fd["reject_rate"]
    med = fd["median_interval"]
    lines += [
        f"- 틱 {fd['ticks']:,} · 틱 간격 중앙값 {med if med is not None else '-'}초 "
        f"(목표 `POLL_INTERVAL_SEC` {fd['poll_interval']:g}초)",
        f"- 호가 조회 EGW00201 거부율 {rate:.1%} (재시도 경고 {fd['quote_rejects']} ÷ "
        f"(성공 틱 {fd['ticks']} + 경고 {fd['quote_rejects']}))",
        f"- 공백 기준 {FEED_GAP_SEC:g}초 이상, {FEED_OFF_HOURS_SEC:g}초 넘는 간격은 그사이 세션이 멈췄을 때만 제외"
        "(세션 밖 - 그날 세션 기록이 없으면 모두), 봇이 돌던 중의 긴 끊김은 공백·끊김 후보로 센다",
    ]
    batt = fd.get("battery") or {}
    if batt.get("switches"):
        lines.append(f"- 배터리로 동작: {batt['switches']}번 · 합계 {batt['sec'] / 60:.0f}분 (전원 이벤트 기준)")
    lines.append("")
    # 틱이 있으면 종목 행도 있다 (feed_summary 는 틱이 나온 종목만 행을 만든다)
    lines += ["| 종목 | 틱 | 간격 중앙값(초) | 공백 횟수 | 공백 합계(초) | 최장 공백(초) | 최장 시작 | 세션 밖 제외 |",
              "|---|---:|---:|---:|---:|---:|---|---:|"]
    for c in fd["codes"]:
        m = c["median_interval"]
        lines.append(f"| {c['code']} | {c['ticks']} | {m if m is not None else '-'} | {c['gaps']} | "
                     f"{c['gap_sec']:g} | {c['max_gap']:g} | {when(c['max_gap_at'])} | {c['off_hours']} |")
    lines += ["", "### 시간대별 틱·호가 조회 거부", "", "| 시 | 틱 | 거부 | 거부율 |", "|---|---:|---:|---:|"]
    for h in fd["by_hour"]:
        n = h["ticks"] + h["rejects"]
        lines.append(f"| {h['hour'] or '?'} | {h['ticks']} | {h['rejects']} | {h['rejects'] / n:.1%} |")
    lines += ["", f"### {FEED_OUTAGE_SEC:g}초 넘는 공백 (네트워크 끊김 후보, 전체 종목)", ""]
    if fd["outages"]:
        lines += [f"- {when(o['start'])} ~ {when(o['end'])} ({o['sec']:g}초){' · 배터리' if o.get('on_battery') else ''}"
                  for o in fd["outages"]]
        if fd["outages_total"] > len(fd["outages"]):
            lines.append(f"- … 외 {fd['outages_total'] - len(fd['outages'])}건")
    else:
        lines.append("없음")
    return lines


def analyze(log_dir: Optional[str | Path] = None, days: int = 1, end: Optional[date] = None,
            top: int = 15, shadow: bool = False, feed: Optional[bool] = None) -> Dict[str, Any]:
    """기간 로그를 집계한다. 파일별 증분 캐시를 써서 반복 호출(대시보드 폴링)이 빠르다.

    Args:
        log_dir: 로그 폴더 (None 이면 resolve_log_dir 규칙).
        days: 분석 일수 (1 미만이면 1).
        end: 마지막 날짜 (None 이면 오늘).
        top: 결과에 담을 오류 묶음 수 (심각도·횟수 순).
        shadow: True 면 섀도(가상) 매매 비교(`shadow_report.shadow_summary`)·매수 보류 신호의 섀도 대조
            (`shadow_report.blocked_summary`)·실제 체결 대조(`fills_report.fills_summary`)도 담는다 (보고서용, 캐시 없이
            파일을 다시 읽으므로 폴링 요약에는 쓰지 않는다).
        feed: True 면 시세 수집 상태(`feed_summary`, 틱 파일 전체를 읽음)도 담고 조치 제안에 반영한다.
            None 이면 shadow 와 같게 (보고서에는 들어가고 폴링 요약에는 빠진다).

    Returns:
        period·log_dir·levels·error_groups_total·errors·api·ledger_trace(원장 한도 첫 거부의 직전 원장 호출:
        idle 건수·busy {경로 끝: 건수})·events·reviews·order_fail_samples·suggestions (+ shadow·blocked·fills, + feed).
    """
    root = resolve_log_dir(log_dir)
    end = end or date.today()
    ds = _dates(end, max(1, days))

    def aggs(kind: str) -> List[_FileAgg]:
        """기간 안의 kind 파일 집계들 (없는 파일 제외)."""
        out = [_file_agg(root / f"{kind}-{d.isoformat()}.jsonl", kind) for d in ds]
        return [a for a in out if a is not None]

    # --- 전체 로그: 레벨 분포 -------------------------------------------------
    levels: Counter = Counter()
    for a in aggs("bot"):
        levels.update(a.levels)

    # --- 오류 묶음 + API 실패 (날짜 순으로 합침) ---------------------------------
    groups: Dict[str, Dict[str, Any]] = {}
    api: Dict[str, Counter] = defaultdict(Counter)
    ledger_trace: Counter = Counter()
    for a in aggs("errors"):
        ledger_trace.update(a.ledger_trace)
        for fp, g in a.groups.items():
            cur = groups.get(fp)
            if cur is None:
                groups[fp] = dict(g)
                continue
            cur["count"] += g["count"]
            cur["last"] = g["last"]
            if g["level"] in ("ERROR", "CRITICAL") and cur["level"] == "WARNING":
                cur["level"] = g["level"]
        for url, c in a.api.items():
            api[url].update(c)

    sev = {"CRITICAL": 0, "ERROR": 1, "WARNING": 2}
    errors = sorted(groups.values(), key=lambda g: (sev.get(g["level"], 3), -g["count"]))

    # --- 이벤트 --------------------------------------------------------------
    ev: Counter = Counter()
    review_by_source: Dict[str, Counter] = defaultdict(Counter)
    order_fail_samples: List[str] = []
    for a in aggs("events"):
        ev.update(a.events)
        for src, c in a.reviews.items():
            review_by_source[src].update(c)
        order_fail_samples.extend(a.fail_samples[:5 - len(order_fail_samples)])

    result = {
        "period": {"start": ds[0].isoformat(), "end": ds[-1].isoformat(), "days": len(ds)},
        "log_dir": str(root),
        "levels": dict(levels),
        "error_groups_total": len(errors),
        "errors": errors[:top],
        "api": {url: dict(c) for url, c in sorted(api.items(), key=lambda kv: -sum(kv[1].values()))},
        "ledger_trace": {"idle": ledger_trace["idle"],
                         "busy": {k[5:]: v for k, v in ledger_trace.most_common() if k.startswith("busy:")}},
        "events": dict(ev),
        "reviews": {k: dict(v) for k, v in review_by_source.items()},
        "order_fail_samples": order_fail_samples,
    }
    if shadow if feed is None else feed:
        result["feed"] = feed_summary(root, days=len(ds), end=ds[-1])
    result["suggestions"] = suggest(result)
    if shadow:
        from .fills_report import fills_summary  # 두 모듈이 이 모듈을 import 하므로 지연 import
        from .shadow_report import blocked_summary, shadow_summary

        result["shadow"] = shadow_summary(root, days=len(ds), end=ds[-1])
        result["blocked"] = blocked_summary(root, days=len(ds), end=ds[-1])
        result["fills"] = fills_summary(root, days=len(ds), end=ds[-1])
    return result


def _ledger_suggestion(per_day: float, trace: Dict[str, Any]) -> str:
    """계좌 계열 초당 호출 초과 → 제안 한 줄. 원장 한도 진단 문구(직전 원장 호출)가 있으면 그것으로 원인을 가른다.

    2026-10-22 실전: 잔고 조회는 약 20초에 한 번인데 첫 시도의 약 12% 가 거부됐고, 첫 거부 141건 모두 직전
    `_LEDGER_TRACE_SEC` 초 안에 다른 원장 호출이 없었다 - 간격을 늘리라는 예전 제안은 효과가 없었다(research-log §2-13).

    Args:
        per_day: 하루 평균 초당 호출 초과 재시도 수 (계좌 계열 경로).
        trace: analyze 결과의 ledger_trace (idle·busy). 진단 문구가 없는 예전 로그면 비어 있다.

    Returns:
        제안 문장.
    """
    head = f"잔고·체결 조회(계좌 계열) 초당 호출 초과가 하루 평균 {per_day:.0f}회"
    idle, busy = trace.get("idle", 0), trace.get("busy") or {}
    first = idle + sum(busy.values())
    if first and idle >= first * LEDGER_IDLE_RATIO:
        return (f"🟡 {head} - 원장 한도(EGW00215) 첫 거부 {first}건 중 {idle}건이 직전 {_LEDGER_TRACE_SEC}초 안에 "
                "다른 원장 호출이 없었습니다. 우리 호출 간격이 아니라 KIS 쪽 제한이라 `KIS_BALANCE_MIN_INTERVAL_SEC` 를 "
                "늘려도 줄지 않습니다 (대부분 재시도로 회복 - 끝까지 실패한 건은 엔드포인트별 표의 재시도 소진).")
    overlap = ""
    if busy:
        path, n = next(iter(busy.items()))
        overlap = (f" (원장 한도 첫 거부 {first}건 중 {first - idle}건이 직전 {_LEDGER_TRACE_SEC}초 안 원장 호출과 겹침 - "
                   f"최다 `{path}` {n}건)")
    return f"🟠 {head}{overlap} - `.env` 의 `KIS_BALANCE_MIN_INTERVAL_SEC`(기본 1초)를 늘리는 것을 검토하세요."


def suggest(r: Dict[str, Any]) -> List[str]:
    """집계 수치 → 다음 조치 제안 (우선순위 순)

    Args:
        r: analyze 결과 (suggestions 제외 필드).

    Returns:
        제안 문장 목록 (없으면 "특이사항 없음" 한 줄).
    """
    out: List[str] = []
    crashes = [g for g in r["errors"] if g.get("exc")]
    if crashes:
        g = crashes[0]
        out.append(f"🔴 처리되지 않은 예외 {len(crashes)}종 - 최다: `{g['exc_type']}` at `{g['where']}` "
                   f"({g['count']}회). 스택 트레이스를 보고 코드 수정이 필요합니다.")
    if r["events"].get("kill_switch"):
        out.append(f"🔴 킬 스위치 {r['events']['kill_switch']}회 발동 - 계좌와 미체결을 확인하고 원인을 기록하세요.")
    if r["events"].get("bot_errors"):
        out.append(f"🔴 봇 오류 정지 {r['events']['bot_errors']}회 - 이벤트의 오류 메시지를 확인하세요.")
    if r["events"].get("orders_failed"):
        out.append(f"🟠 주문 실패 {r['events']['orders_failed']}건 - 주문 가능 금액·호가단위·장 운영시간을 확인하세요.")

    def limited(match: Callable[[str], bool]) -> int:
        """경로가 match 를 만족하는 엔드포인트들의 초당 호출 초과 재시도 수."""
        return sum(c.get("rate_limited", 0) for url, c in r["api"].items() if match(url))

    reqfail = sum(v for c in r["api"].values() for k, v in c.items() if k.startswith("request_failed"))
    http = sum(v for c in r["api"].values() for k, v in c.items() if k.startswith("http_"))
    per_day = max(1, r["period"]["days"])
    interval_var = _interval_var(r["log_dir"])
    # 초당 호출 초과는 경로별로 고칠 곳이 다르다. 호가 조회는 틱 파일이 있으면 건수가 아니라 거부율로 본다
    # (시세 수집 상태 제안) - 7종목 1초 폴링이면 1.5% 만 거부돼도 하루 2,000건이라 건수 기준은 늘 경고가 떴다.
    quote = limited(lambda u: _QUOTE_PATH in u)
    ledger = limited(lambda u: u.startswith(_LEDGER_PATH))
    other = limited(lambda u: _QUOTE_PATH not in u and not u.startswith(_LEDGER_PATH))
    has_feed_rate = bool(r.get("feed") and r["feed"].get("ticks"))
    if not has_feed_rate and quote / per_day > 50:
        out.append(f"🟠 호가 조회 초당 호출 초과가 하루 평균 {quote / per_day:.0f}회 - 관심종목 수를 줄이거나 "
                   f"`.env` 의 {interval_var} 를 늘리는 것을 검토하세요.")
    if ledger / per_day > 50:
        out.append(_ledger_suggestion(ledger / per_day, r.get("ledger_trace") or {}))
    if other / per_day > 50:
        out.append(f"🟠 초당 호출 초과가 하루 평균 {other / per_day:.0f}회 - `.env` 의 {interval_var} 를 "
                   "늘리는 것을 검토하세요.")
    pc_side = sum(v for c in r["api"].values() for k, v in c.items()
                  if k.startswith("cause:") and k[6:] in _PC_SIDE_CAUSES)
    if reqfail and pc_side * 2 >= reqfail:
        out.append(f"🟠 KIS 요청 실패 {reqfail}회 중 {pc_side}회가 DNS·연결 실패(PC 쪽) - 인터넷 연결과 PC 절전을 확인하세요 "
                   "(노트북은 화면이 꺼지면 대기로 들어가 네트워크가 끊깁니다, USER_GUIDE 4장).")
    elif reqfail:
        out.append(f"🟠 KIS 요청 실패(타임아웃 등) {reqfail}회 - 특정 시간대에 몰렸다면 서버 지연, "
                   "계속된다면 네트워크를 확인하세요.")
    if http:
        out.append(f"🟠 KIS HTTP 오류 {http}회 - 엔드포인트별 표에서 상태코드를 확인하세요 (401/403 이면 토큰·앱키).")
    if r.get("feed"):
        out += _feed_suggestions(r["feed"], interval_var, multi_day=per_day > 1)
    for src, c in r["reviews"].items():
        total = c.get("approved", 0) + c.get("rejected", 0)
        if total >= 10 and c.get("approved", 0) == 0:
            out.append(f"🟡 검토기 `{src}` 가 {total}건 모두 거절 - 기준이 너무 엄격하지 않은지 확인하세요.")
    if not out:
        out.append("🟢 특이사항 없음")
    return out


# =============================================================================
# 보고서
# =============================================================================

def render_markdown(r: Dict[str, Any]) -> str:
    """analyze 결과 → 마크다운 보고서 (요약·제안·오류 유형·스택 상위 3·KIS API 실패·검토·주문 실패 샘플
    + feed 가 있으면 시세 수집 상태, fills 가 있으면 실제 체결 대조, shadow 가 있으면 프리셋 가상 비교,
    blocked 에 막힌 신호가 있으면 매수 보류 신호의 섀도 대조).

    Args:
        r: analyze 결과.

    Returns:
        보고서 본문.
    """
    p = r["period"]
    title = p["end"] if p["days"] == 1 else f"{p['start']} ~ {p['end']}"
    lines = [f"# 봇 로그 분석 보고서 ({title})", ""]
    lv = r["levels"]
    lines += [
        f"- 로그: INFO {lv.get('INFO', 0)} · WARNING {lv.get('WARNING', 0)} · "
        f"ERROR {lv.get('ERROR', 0)} · CRITICAL {lv.get('CRITICAL', 0)}",
        f"- 이벤트: 세션 {r['events'].get('sessions', 0)} · 주문 성공 {r['events'].get('orders_ok', 0)} · "
        f"주문 실패 {r['events'].get('orders_failed', 0)} · 킬 스위치 {r['events'].get('kill_switch', 0)}",
        "", "## 다음 조치 제안", "",
    ]
    lines += [f"{i}. {s}" for i, s in enumerate(r["suggestions"], 1)]

    lines += ["", f"## 오류 유형 (상위 {len(r['errors'])} / 전체 {r['error_groups_total']})", ""]
    if r["errors"]:
        lines += ["| 수준 | 횟수 | 마지막 | 위치 | 유형 |", "|---|---:|---|---|---|"]
        for g in r["errors"]:
            fp = g["fingerprint"].replace("|", "\\|")
            lines.append(f"| {g['level']} | {g['count']} | {str(g['last'])[5:19]} | `{g['where']}` | {fp} |")
        for g in [g for g in r["errors"] if g.get("exc")][:3]:
            lines += ["", f"### {g['exc_type']} ({g['count']}회) - `{g['where']}`", "", "```", g["exc"], "```"]
    else:
        lines.append("오류 없음")

    lines += ["", "## KIS API 실패 (엔드포인트별)", ""]
    if r["api"]:
        lines += ["| 엔드포인트 | 초당 호출 초과 | 재시도 소진 | 요청 실패 | HTTP 오류 |", "|---|---:|---:|---:|---:|"]
        for url, c in r["api"].items():
            rf = sum(v for k, v in c.items() if k.startswith("request_failed"))
            he = ", ".join(f"{k[5:]}×{v}" for k, v in c.items() if k.startswith("http_")) or "0"
            lines.append(f"| `{url}` | {c.get('rate_limited', 0)} | {c.get('rate_exhausted', 0)} | {rf} | {he} |")
    else:
        lines.append("실패 없음")
    trace = r.get("ledger_trace") or {}
    busy = trace.get("busy") or {}
    if trace.get("idle") or busy:
        shown = ", ".join(f"`{k}` {v}" for k, v in list(busy.items())[:3])
        lines += ["", f"- 원장 한도(EGW00215) 첫 거부의 직전 {_LEDGER_TRACE_SEC}초 안 다른 원장 호출: "
                      f"없음 {trace.get('idle', 0)}건 · 있음 {sum(busy.values())}건{f' ({shown})' if shown else ''}"]
    if r.get("feed"):
        lines += render_feed_markdown(r["feed"], multi_day=p["days"] > 1)

    lines += ["", "## 시그널 검토", ""]
    if r["reviews"]:
        for src, c in r["reviews"].items():
            lines.append(f"- `{src}`: 승인 {c.get('approved', 0)} · 거절 {c.get('rejected', 0)}")
    else:
        lines.append("검토 기록 없음")
    if r["order_fail_samples"]:
        lines += ["", "## 주문 실패 샘플", ""] + [f"- {s}" for s in r["order_fail_samples"]]
    if r.get("fills"):
        from .fills_report import render_fills_markdown

        lines += render_fills_markdown(r["fills"])
    if r.get("shadow"):
        from .shadow_report import render_shadow_markdown

        lines += render_shadow_markdown(r["shadow"])
    if r.get("blocked"):
        from .shadow_report import render_blocked_markdown

        lines += render_blocked_markdown(r["blocked"])
    lines.append("")
    return "\n".join(lines)


def write_report(log_dir: Optional[str | Path] = None, days: int = 1, end: Optional[date] = None,
                 result: Optional[Dict[str, Any]] = None, session_end: bool = False) -> Path:
    """보고서 파일 저장. result 를 주면 다시 분석하지 않는다 (저장한 본문도 필요하면 `write_report_text`)

    Args:
        log_dir: 로그 폴더 (보고서는 그 아래 reports/).
        days: 분석 일수 (1 이면 report-날짜.md, 아니면 report-시작_끝.md).
        end: 마지막 날짜 (None 이면 오늘).
        result: 이미 계산한 analyze 결과.
        session_end: 세션 종료 보고서(`main.write_daily_report` - 체결 내역 조회를 한 뒤)면 True.

    Returns:
        저장한 보고서 경로.

    Raises:
        OSError: 폴더 생성·쓰기 실패 (끝 절을 만들다 난 예외는 올리지 않는다 - `day_sections`).
    """
    return write_report_text(log_dir, days, end, result, session_end)[0]


def write_report_text(log_dir: Optional[str | Path] = None, days: int = 1, end: Optional[date] = None,
                      result: Optional[Dict[str, Any]] = None, session_end: bool = False) -> Tuple[Path, str]:
    """`write_report` 와 같고 저장한 본문도 돌려준다.

    화면 출력(`analyze_logs.py`)·대시보드 응답은 이 본문을 쓴다 - 저장한 파일을 다시 읽으면 그사이 다른 저장(세션 종료
    보고서·`analyze_logs.py`·다른 대시보드 요청)이 덮어쓴 내용이나 쓰는 중인 파일을 읽을 수 있다(2026-11-20 검증).

    Args:
        log_dir: 로그 폴더 (보고서는 그 아래 reports/).
        days: 분석 일수 (1 이면 report-날짜.md, 아니면 report-시작_끝.md).
        end: 마지막 날짜 (None 이면 오늘).
        result: 이미 계산한 analyze 결과.
        session_end: 세션 종료 보고서면 True (`day_sections`).

    Returns:
        (저장한 보고서 경로, 저장한 본문).

    Raises:
        OSError: 폴더 생성·쓰기 실패.
    """
    r = result or analyze(log_dir, days=days, end=end, shadow=True)
    root = resolve_log_dir(log_dir)
    out_dir = root / "reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    name = f"report-{r['period']['end']}.md" if days == 1 else f"report-{r['period']['start']}_{r['period']['end']}.md"
    path = out_dir / name
    text = render_markdown(r)
    if days == 1:  # 하루치 절이라 하루 보고서에만, 기록이 있는 날만 끝에 덧붙인다
        for section in day_sections(root, date.fromisoformat(r["period"]["end"]), session_end):
            text = text.rstrip() + "\n\n" + section
    path.write_text(text, encoding="utf-8")
    return path, text


def day_sections(log_dir: Optional[str | Path], day: date, session_end: bool = False) -> List[str]:
    """그날 자산배분·오버나잇 기록을 보고서 절로 (기록 파일이 있는 것만, 이 순서로).

    세션 종료 보고서·`analyze_logs.py`·대시보드가 모두 `write_report` 로 같은 파일을 쓰므로 여기서 붙인다 - 예전엔
    세션 종료 때만 붙여, 장 마감 점검이 보고서를 다시 쓰면 절이 사라졌다(2026-11-19). 절 하나를 만들다 예외가 나면
    (깨진 기록·코드 결함) 그 절 자리에 한 줄 안내를 넣고 스택과 함께 오류 로그를 남긴다 - 예외가 그대로 올라가면 보고서
    파일 자체가 안 써진다(2026-11-20 코드 리뷰).

    Args:
        log_dir: 로그 폴더 (None 이면 resolve_log_dir 규칙).
        day: 날짜.
        session_end: 세션 종료 보고서면 True - 오버나잇 절이 체결 내역 파일이 없는 것을 '아직'(장 마감 전)이 아니라
            조회 실패로 적는다.

    Returns:
        "## 자산배분"·"## 오버나잇" 으로 시작하는 마크다운 목록 (없으면 빈 목록).
    """
    root = resolve_log_dir(log_dir)
    out: List[str] = []
    for kind, title in (("alloc", "자산배분"), ("overnight", "오버나잇")):
        try:
            section = _day_section(kind, root, day, session_end)
        except Exception as e:  # 절 하나 때문에 보고서 본문을 잃지 않게
            logger.exception("보고서 %s 절을 만들지 못했습니다 (%s-%s.jsonl)", title, kind, day.isoformat())
            section = (f"## {title}\n\n- 절을 만들지 못했습니다 ({type(e).__name__}: {e}) - "
                       f"{kind}-{day.isoformat()}.jsonl·오류 로그 확인\n")
        if section:
            out.append(section)
    return out


def _day_section(kind: str, root: Path, day: date, session_end: bool) -> Optional[str]:
    """하루 보고서 끝 절 하나 (기록 파일이 없으면 None).

    두 모듈이 이 모듈을 import 하므로 지연 import - import 실패도 그 절 하나로 막는다.

    Args:
        kind: "alloc"(자산배분) 또는 "overnight"(오버나잇).
        root: 로그 폴더.
        day: 날짜.
        session_end: 세션 종료 보고서인지 (오버나잇 절에만 넘긴다).

    Returns:
        그 절의 마크다운 또는 None.
    """
    if kind == "alloc":
        from .alloc_report import alloc_section

        return alloc_section(root, day)
    from .overnight_report import overnight_section

    return overnight_section(root, day, session_end=session_end)
