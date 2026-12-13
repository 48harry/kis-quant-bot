"""대시보드 뉴스 스탠스: 설정(실전 '스탠스 한도 변경' 확인 문구·SettingsModel 필드·설정 화면)과
GET /api/news·POST /api/news/override·'뉴스 스탠스' 칸 (KIS 호출 없음)."""

from __future__ import annotations

import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from dashboard.app import NEWS_CONFIRM
from dashboard.schemas import SettingsModel
from strategy_builder.runtime import BOT_STATE, BotSettings, news_stance
from strategy_builder.runtime.news_stance import STATUS_LABELS, stance_path, write_stance
from strategy_builder.strategies.news import FACTOR_LABELS, FACTORS, GRADE_LABELS, SATELLITE_NAMES
from tests.news_samples import sample_event, sample_stance
from tests.test_profiles import real_client  # noqa: F401 - 실전 대시보드 픽스처

NEWS_FIELDS = ("news_enabled", "news_tilt_max_pct", "news_sat_each_pct", "news_sat_max_pct")
NEWS_LIMIT_FIELDS = NEWS_FIELDS[1:]


def _settings(c) -> dict:
    return c.get("/api/settings").json()["settings"]


def _events() -> list:
    return [e["message"] for e in BOT_STATE.snapshot()["events"]]


# ---- 실전 확인 문구 -------------------------------------------------------------------------------


def test_confirm_phrase_constant():
    assert NEWS_CONFIRM == "스탠스 한도 변경"


def test_real_raise_needs_confirm(real_client):  # noqa: F811
    body = {**_settings(real_client), "news_tilt_max_pct": 15}
    r = real_client.put("/api/settings", json=body)
    assert r.status_code == 400 and "스탠스 한도 변경" in r.json()["detail"]
    assert "스탠스 기울기 한도 변경 10 → 15" in r.json()["detail"]
    assert r.headers.get("X-Error-Field") == "news_tilt_max_pct"
    assert _settings(real_client)["news_tilt_max_pct"] == 10  # 거부되면 저장·적용되지 않음


def test_real_raise_with_confirm_ok(real_client):  # noqa: F811
    body = {**_settings(real_client), "news_tilt_max_pct": 15}
    r = real_client.put("/api/settings", json={**body, "confirm": "스탠스 한도 변경"})
    assert r.status_code == 200 and r.json()["settings"]["news_tilt_max_pct"] == 15
    assert _settings(real_client)["news_tilt_max_pct"] == 15
    assert "스탠스 기울기 한도 변경 10 → 15" in _events()
    import main
    assert main.NEWS_LIMITS.tilt_max_pct == 15.0  # 저장과 함께 즉시 반영 (conftest 가 테스트 뒤 되돌림)


def test_real_wrong_phrase_is_refused(real_client):  # noqa: F811
    body = {**_settings(real_client), "news_sat_each_pct": 6}
    r = real_client.put("/api/settings", json={**body, "confirm": "상한 변경"})
    assert r.status_code == 400 and "'스탠스 한도 변경'" in r.json()["detail"]
    assert r.headers.get("X-Error-Field") == "news_sat_each_pct"


@pytest.mark.parametrize("field, new, label", [
    ("news_sat_each_pct", 6, "위성 종목당 상한 변경 5 → 6"),
    ("news_sat_max_pct", 12.5, "위성 합계 상한 변경 10 → 12.5"),
])
def test_real_raise_each_limit_needs_confirm(real_client, field, new, label):  # noqa: F811
    body = {**_settings(real_client), field: new}
    r = real_client.put("/api/settings", json=body)
    assert r.status_code == 400 and label in r.json()["detail"] and r.headers.get("X-Error-Field") == field
    assert real_client.put("/api/settings", json={**body, "confirm": NEWS_CONFIRM}).status_code == 200
    assert label in _events()


def test_real_several_raises_need_one_phrase(real_client):  # noqa: F811
    body = {**_settings(real_client), "news_tilt_max_pct": 12, "news_sat_each_pct": 8, "news_sat_max_pct": 14}
    r = real_client.put("/api/settings", json=body)
    detail = r.json()["detail"]
    assert r.status_code == 400 and detail.count("'스탠스 한도 변경'") == 1 and "여러 개는 쉼표" not in detail
    assert all(x in detail for x in ("기울기 한도 변경 10 → 12", "위성 종목당 상한 변경 5 → 8", "위성 합계 상한 변경 10 → 14"))
    assert real_client.put("/api/settings", json={**body, "confirm": NEWS_CONFIRM}).status_code == 200


def test_real_news_phrase_comma_separated_with_cap_phrase(real_client):  # noqa: F811
    body = {**_settings(real_client), "news_tilt_max_pct": 12, "alloc_max_order_amount": 500_000}
    r = real_client.put("/api/settings", json={**body, "confirm": "상한 변경"})
    assert r.status_code == 400 and "스탠스 한도 변경" in r.json()["detail"] and "여러 개는 쉼표" in r.json()["detail"]
    assert real_client.put("/api/settings", json={**body, "confirm": "상한 변경, 스탠스 한도 변경"}).status_code == 200


def test_real_lower_limits_no_confirm(real_client):  # noqa: F811
    lower = {**_settings(real_client), "news_tilt_max_pct": 5, "news_sat_each_pct": 2, "news_sat_max_pct": 4}
    assert real_client.put("/api/settings", json=lower).status_code == 200
    assert "스탠스 기울기 한도 변경 10 → 5" in _events()  # 내리는 변경도 이벤트로는 남는다


def test_real_disable_and_enable_no_confirm(real_client):  # noqa: F811
    off = {**_settings(real_client), "news_enabled": False}
    assert real_client.put("/api/settings", json=off).status_code == 200
    assert _settings(real_client)["news_enabled"] is False
    assert any("news_enabled True→False" in m for m in _events())  # 일반 설정 변경 이벤트에 들어감
    assert not any("스탠스" in m for m in _events())  # 끄는 건 한도 변경이 아님
    assert real_client.put("/api/settings", json={**off, "news_enabled": True}).status_code == 200  # 켜는 것도 확인 불필요


def test_real_unchanged_limits_need_no_confirm(real_client):  # noqa: F811
    body = {**_settings(real_client), "alloc_band_pct": 4}
    assert real_client.put("/api/settings", json=body).status_code == 200
    assert not any("스탠스" in m for m in _events())


def test_real_raise_back_up_after_lowering_asks_again(real_client):  # noqa: F811
    cur = _settings(real_client)
    assert real_client.put("/api/settings", json={**cur, "news_tilt_max_pct": 5}).status_code == 200
    r = real_client.put("/api/settings", json={**cur, "news_tilt_max_pct": 8})
    assert r.status_code == 400 and "기울기 한도 변경 5 → 8" in r.json()["detail"]


def test_demo_raise_no_confirm(client):
    body = {**_settings(client), "news_tilt_max_pct": 20, "news_sat_each_pct": 9, "news_sat_max_pct": 20}
    r = client.put("/api/settings", json=body)
    assert r.status_code == 200 and r.json()["settings"]["news_sat_max_pct"] == 20
    assert "스탠스 기울기 한도 변경 10 → 20" in _events()


def test_out_of_range_is_rejected_with_field_header(client):
    r = client.put("/api/settings", json={**_settings(client), "news_tilt_max_pct": 21})
    assert r.status_code == 400 and r.headers.get("X-Error-Field") == "news_tilt_max_pct"
    r = client.put("/api/settings", json={**_settings(client), "news_sat_each_pct": 8, "news_sat_max_pct": 5})
    assert r.status_code == 400 and r.headers.get("X-Error-Field") == "news_sat_each_pct"
    assert "합계 상한 이하" in r.json()["detail"]


def test_settings_endpoint_returns_news_fields(client):
    s = _settings(client)
    assert (s["news_enabled"], s["news_tilt_max_pct"], s["news_sat_each_pct"], s["news_sat_max_pct"]) == (
        True, 10, 5, 10)


# ---- 모델·화면 ------------------------------------------------------------------------------------


def test_settings_model_defaults_match():
    """SettingsModel 에 뉴스 필드 4개가 있고 기본값이 BotSettings 와 같다 (빠진 필드는 extra=forbid 로 422)."""
    want = BotSettings().to_dict()
    for name in NEWS_FIELDS:
        assert name in SettingsModel.model_fields, name
        assert SettingsModel.model_fields[name].default == want[name], name
    # 거꾸로: BotSettings 의 news_* 는 모두 모델에 있다
    assert {k for k in want if k.startswith("news_")} == set(NEWS_FIELDS) | {"news_auto"}


def test_settings_page_has_news_auto(client):
    assert SettingsModel.model_fields["news_auto"].default is False
    html = client.get("/").text
    risk = re.search(r'<section class="tab-panel" data-panel="risk".*?</section>', html, re.S).group(0)
    assert 'type="checkbox" name="news_auto"' in risk and "뉴스 자동 분석" in risk
    js = client.get("/static/app.js").text
    assert '"news_auto"' in re.search(r"const BOOL_FIELDS = \[(.*?)\];", js, re.S).group(1)


def test_real_toggle_news_auto_no_confirm(real_client):  # noqa: F811
    assert _settings(real_client)["news_auto"] is True  # 실전 기본 켬
    off = {**_settings(real_client), "news_auto": False}
    assert real_client.put("/api/settings", json=off).status_code == 200
    assert _settings(real_client)["news_auto"] is False
    assert real_client.put("/api/settings", json={**off, "news_auto": True}).status_code == 200
    assert _settings(real_client)["news_auto"] is True


def test_index_has_news_group_in_risk_tab_and_no_inline_code(client):
    html = client.get("/").text
    risk = re.search(r'<section class="tab-panel" data-panel="risk".*?</section>', html, re.S).group(0)
    assert "뉴스 스탠스" in risk
    for name in NEWS_FIELDS:
        assert f'name="{name}"' in risk
    assert 'type="checkbox" name="news_enabled"' in risk
    for name in NEWS_LIMIT_FIELDS:
        m = re.search(rf'<input[^>]*name="{name}"[^>]*>', risk)
        assert m and 'type="number"' in m.group(0) and 'step="0.5"' in m.group(0)
        assert 'min="0"' in m.group(0) and 'max="20"' in m.group(0)
    news = re.search(r"<legend>뉴스 스탠스</legend>.*?</fieldset>", risk, re.S).group(0)
    assert "자산배분 비중에 반영" in news and "끄면 지금 전략 그대로" in news
    assert "초단타" not in news  # 초단타는 시장 스탠스(1단계 칸) - 뉴스는 자산배분 전용 (2026-10-29)
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html) and " style=" not in html


def test_app_js_lists_news_fields(client):
    js = client.get("/static/app.js").text
    flo = re.search(r"const FLOAT_FIELDS = \[(.*?)\];", js, re.S).group(1)
    boo = re.search(r"const BOOL_FIELDS = \[(.*?)\];", js, re.S).group(1)
    for name in NEWS_LIMIT_FIELDS:
        assert f'"{name}"' in flo
    assert '"news_enabled"' in boo
    assert '"스탠스 한도 변경"' in js  # 실전 저장 전 확인 창이 문구를 안내 (서버가 같은 규칙으로 다시 검사)


# =====================================================================================================
# GET /api/news · POST /api/news/override
# =====================================================================================================

FRI_MORNING = datetime(2026, 10, 23, 9, 30)  # 시간대 없음 = 서울. 샘플 스탠스(09:14:05 작성)보다 뒤
PLAN = {
    "weights": {"069500": 0.25, "143850": 0.25, "133690": 0.25, "132030": 0.25},
    "names": {"069500": "KODEX 200", "143850": "KODEX 미국S&P500(H)", "133690": "TIGER 미국나스닥100",
              "132030": "KODEX 골드선물(H)"},
    "last_bar": "2026-10-22",
}


class _Clock:
    """바꿀 수 있는 가짜 시계 (NEWS 저장소의 `_now` 자리)."""

    def __init__(self) -> None:
        """금요일 아침으로 시작한다."""
        self.t = FRI_MORNING

    def __call__(self) -> datetime:
        """지금 시각."""
        return self.t


@pytest.fixture
def news_clock(monkeypatch) -> _Clock:
    """NEWS 저장소 시계를 샘플 스탠스 바로 뒤로 (실제 시계에서는 샘플의 작성 시각이 '미래'라 거부된다)."""
    clock = _Clock()
    monkeypatch.setattr(news_stance.NEWS, "_now", clock)
    return clock


def _save(raw=None) -> None:
    """스탠스 파일(테스트 임시 경로)에 저장한다."""
    write_stance(raw or sample_stance(), now=FRI_MORNING)


def _news(c) -> dict:
    """GET /api/news 본문."""
    r = c.get("/api/news")
    assert r.status_code == 200, r.text
    return r.json()


def _no_header(c, method: str, url: str, **kw):
    """화면 헤더(X-Dashboard-Client)를 뺀 요청 - 다른 사이트의 <img>·<form> 이 보내는 모양."""
    req = c.build_request(method, url, **kw)
    del req.headers["X-Dashboard-Client"]
    return c.send(req)


def test_news_none(client, news_clock):
    n = _news(client)
    assert n["status"] == "none" and n["status_label"] == "없음" and n["reason"] == ""
    assert n["stance"] is None and n["enabled"] is True and n["override"] is False
    assert n["alloc"] == {} and n["preview"] is None
    # 초단타는 뉴스 스탠스를 쓰지 않는다 (2026-10-29 - 시장 스탠스로 대체) - 초단타 필드가 없다
    assert not [k for k in n if k.startswith("scalp")]


def test_news_active_payload(client, news_clock):
    _save()
    n = _news(client)
    assert n["status"] == "active" and n["status_label"] == "적용 중" and n["reason"] == ""
    s = n["stance"]
    assert s["source"] == "scheduled" and s["summary"].startswith("중동 긴장 확대")
    ev = s["events"][0]
    assert ev["title"] == "이스라엘-이란 무력 충돌 확대" and ev["severity"]["grade"] == "high"
    assert ev["evidence"][0]["url"] == "https://example.com/reuters/mideast-clashes"
    # 사건 세기 high 1.5 x escalating 1.3 x not_yet 1.0 = 1.95 (자산배분은 weeks 가중 1.0)
    assert n["alloc"]["geopolitics"] == pytest.approx(1.95) and n["alloc"]["oil"] == pytest.approx(1.95)
    assert set(n["alloc"]) == set(FACTORS)
    assert not [k for k in n if k.startswith("scalp")]
    assert n["satellites"] == SATELLITE_NAMES and len(n["satellites"]) == 4
    assert n["enabled"] is True and n["override"] is False


def test_news_labels_are_the_shared_tables(client, news_clock):
    labels = _news(client)["labels"]
    assert labels["factors"] == FACTOR_LABELS and list(labels["factors"]) == list(FACTORS)  # 순서도 같다
    assert labels["grades"] == GRADE_LABELS and labels["grades"]["severity"]["extreme"] == "극단"
    assert labels["status"] == STATUS_LABELS and labels["status"]["disabled_today"] == "오늘 끔"


def test_news_invalid_reason(client, news_clock):
    stance_path().write_text("{ 깨진 파일", encoding="utf-8")
    n = _news(client)
    assert n["status"] == "invalid" and n["status_label"] == "형식 오류" and "JSON" in n["reason"]
    assert n["stance"] is None and n["alloc"] == {} and n["preview"] is None


def test_news_invalid_reason_does_not_leak_local_paths(client, news_clock):
    stance_path().mkdir(parents=True)  # 파일 자리에 폴더 - 읽기 오류 문구에 경로가 들어간다
    n = _news(client)
    assert n["status"] == "invalid" and "읽지 못했습니다" in n["reason"]
    home = str(Path.home())
    assert home not in n["reason"]
    if str(stance_path()).lower().startswith(home.lower()):  # Windows 임시 폴더는 홈 아래 - '~' 로 줄어든다
        assert "~" in n["reason"]


def test_news_stale_carries_stance_without_intensities(client, news_clock):
    _save()
    news_clock.t = datetime(2026, 11, 2, 9, 30)  # 평일 6일 뒤
    n = _news(client)
    assert n["status"] == "stale" and n["status_label"] == "오래됨" and "평일" in n["reason"]
    assert n["stance"] is not None and n["alloc"] == {}


def test_news_preview_from_bot_plan(client, news_clock):
    _save()
    BOT_STATE.update_alloc(plan=PLAN)
    n = _news(client)
    p = n["preview"]
    assert "골드" in p and "%p" in p and "KODEX 200" in p
    assert "PLUS K방산" in p  # 위성은 이름표(SATELLITE_NAMES)로
    # 계획 날짜·기본 비중은 읽기 전용으로만 쓴다
    assert BOT_STATE.snapshot(events_limit=0)["alloc"]["plan"]["weights"] == PLAN["weights"]


def test_news_preview_none_without_plan_or_without_stance(client, news_clock):
    _save()
    assert _news(client)["preview"] is None  # 계획 없음
    BOT_STATE.update_alloc(plan={"weights": {}, "names": {}})
    assert _news(client)["preview"] is None  # 빈 계획
    stance_path().unlink()
    BOT_STATE.update_alloc(plan=PLAN)
    assert _news(client)["preview"] is None  # 스탠스 없음


def test_news_preview_limit_failure_text(client, news_clock):
    """조정 비중이 한도 검사를 못 넘으면 기본 비중 그대로라는 문구 (이유 포함)."""
    _save()
    BOT_STATE.update_alloc(plan={"weights": {"069500": 0.9, "132030": 0.4}, "names": {}})
    p = _news(client)["preview"]
    assert p.startswith("한도 검사 실패 - 기본 비중 그대로 (") and p.endswith(")") and "합계" in p


def test_news_preview_rotation_plan_fully_invested(client, news_clock):
    """rotation 계획은 늘 100% 투자라 스탠스로 현금을 만들지 않는다 (예전 기록 = 추세 규칙은 현금이 남는다)."""
    _save(sample_stance(events=[sample_event(factors={"us_market": -1})]))
    plan = {"weights": {"069500": 0.5, "143850": 0.5, "133690": 0.0, "132030": 0.0},
            "names": {"069500": "KODEX 200", "143850": "S&P500(H)", "133690": "나스닥100", "132030": "골드"}}
    BOT_STATE.update_alloc(plan={**plan, "signal": "rotation"})
    p = _news(client)["preview"]
    assert "+1.0%p" in p and "-3.9%p" not in p
    BOT_STATE.update_alloc(plan=plan)
    assert "-3.9%p" in _news(client)["preview"]


def test_news_preview_uses_account_limits(client, news_clock):
    _save()
    BOT_STATE.update_alloc(plan=PLAN)
    wide = _news(client)["preview"]
    body = {**_settings(client), "news_tilt_max_pct": 1, "news_sat_each_pct": 0, "news_sat_max_pct": 0}
    assert client.put("/api/settings", json=body).status_code == 200
    tight = _news(client)["preview"]
    assert tight != wide and "PLUS K방산" not in tight and "%p" in tight  # 위성 0%, 기울기 1%p 안


def test_override_roundtrip_event(client, news_clock):
    _save()
    BOT_STATE.update_alloc(plan=PLAN)
    r = client.post("/api/news/override", json={"disabled": True})
    assert r.status_code == 200 and r.json() == {"ok": True, "message": "뉴스 스탠스를 오늘 껐습니다"}
    assert "뉴스 스탠스를 오늘 껐습니다" in _events()
    n = _news(client)
    assert n["status"] == "disabled_today" and n["status_label"] == "오늘 끔" and n["override"] is True
    # 꺼도 오늘의 스탠스·세기·미리보기는 화면에 남는다 (적용만 안 함)
    assert n["stance"] is not None and n["alloc"]["geopolitics"] == pytest.approx(1.95)
    assert "골드" in n["preview"]
    r = client.post("/api/news/override", json={"disabled": False})
    assert r.status_code == 200 and r.json() == {"ok": True, "message": "뉴스 스탠스를 다시 켰습니다"}
    assert "뉴스 스탠스를 다시 켰습니다" in _events()
    n = _news(client)
    assert n["status"] == "active" and n["override"] is False


def test_override_lasts_one_day(client, news_clock):
    _save()
    assert client.post("/api/news/override", json={"disabled": True}).status_code == 200
    news_clock.t = datetime(2026, 10, 24, 9, 30)  # 다음 날 (토요일 - 스탠스는 아직 오래되지 않음)
    n = _news(client)
    assert n["override"] is False and n["status"] == "active"


def test_news_setting_off_still_shows_stance(client, news_clock):
    _save()
    assert client.put("/api/settings", json={**_settings(client), "news_enabled": False}).status_code == 200
    n = _news(client)
    assert n["status"] == "disabled" and n["status_label"] == "설정 꺼짐" and n["enabled"] is False
    assert n["stance"] is not None and n["alloc"]["geopolitics"] == pytest.approx(1.95)


def test_override_save_failure_is_500_without_paths(client, news_clock, monkeypatch):
    def boom(disabled: bool) -> None:
        raise PermissionError(13, "Permission denied", str(Path.home() / "quant" / "config" / "news_override.demo.json"))

    monkeypatch.setattr(news_stance.NEWS, "set_override", boom)
    r = client.post("/api/news/override", json={"disabled": True})
    detail = r.json()["detail"]
    assert r.status_code == 500 and "저장하지 못했습니다" in detail
    assert str(Path.home()) not in detail and "~" in detail
    assert not any("껐" in m for m in _events())  # 실패했는데 켜짐/꺼짐 이벤트를 남기지 않는다


def test_override_save_failure_real_io(client, news_clock):
    news_stance.override_path().mkdir(parents=True)  # 파일 자리에 폴더 - 이름 바꾸기가 실패한다
    r = client.post("/api/news/override", json={"disabled": True})
    assert r.status_code == 500 and str(Path.home()) not in r.json()["detail"]
    assert _news(client)["override"] is False


def test_override_body_is_validated(client, news_clock):
    assert client.post("/api/news/override", json={}).status_code == 422
    assert client.post("/api/news/override", json={"disabled": "maybe"}).status_code == 422
    assert client.post("/api/news/override", json={"disabled": True, "extra": 1}).status_code == 422
    assert _news(client)["override"] is False


def test_news_requires_header(client, news_clock):
    assert _no_header(client, "GET", "/api/news").status_code == 403
    assert _no_header(client, "POST", "/api/news/override", json={"disabled": True}).status_code == 403
    assert _news(client)["override"] is False  # 헤더 없는 요청은 아무것도 바꾸지 못한다


def test_news_requires_token_when_configured(client, news_clock, monkeypatch):
    monkeypatch.setenv("DASHBOARD_TOKEN", "secret")
    assert client.get("/api/news").status_code == 401
    assert client.post("/api/news/override", json={"disabled": True}).status_code == 401
    ok = {"X-Dashboard-Token": "secret"}
    assert client.get("/api/news", headers=ok).status_code == 200
    assert news_stance.NEWS.override_today() is False
    assert client.post("/api/news/override", json={"disabled": True}, headers=ok).status_code == 200
    assert news_stance.NEWS.override_today() is True


def test_news_makes_no_kis_calls(client, news_clock, monkeypatch):
    from strategy_builder.core import data_fetcher

    def boom(*a, **k):
        raise AssertionError("KIS 호출 금지")

    monkeypatch.setattr(data_fetcher, "get_holdings_checked", boom)
    _save()
    _news(client)
    assert client.post("/api/news/override", json={"disabled": True}).status_code == 200


# ---- 화면 (index.html / app.js) -----------------------------------------------------------------


def test_index_has_news_fold_without_inline_code(client):
    html = client.get("/").text
    fold = re.search(r'<details class="card fold" id="foldNews">.*?</details>', html, re.S)
    assert fold, "뉴스 스탠스 칸이 없다"
    body = fold.group(0)
    assert "뉴스 스탠스" in body
    for ident in ("newsBadge", "newsMeta", "newsSummary", "newsFactors", "newsEvents", "newsPreview",
                  "btnNewsOff", "btnNewsOn"):
        assert f'id="{ident}"' in body, ident
    assert 'id="newsScalp"' not in body and "초단타" not in body  # 뉴스는 자산배분 전용 (2026-10-29)
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html) and " style=" not in html
    assert not re.search(r"\son\w+\s*=", html)  # onclick= 같은 인라인 핸들러 없음 (CSP)


def test_news_off_button_explains_timing(client):
    """'오늘 끄기' 버튼 툴팁: 15:10 전에 누르면 기울기 없이 재조정하며 위성을 팔고, 15:10 이후엔 내일까지 효과 없음."""
    html = client.get("/").text
    btn = re.search(r'<button[^>]*id="btnNewsOff"[^>]*>', html)
    assert btn, "오늘 끄기 버튼이 없다"
    assert ('title="오늘 15:10 재조정 전에 누르면 기울기 없이 재조정하고 들고 있던 위성 ETF 는 팝니다. '
            '15:10 이후에는 내일까지 효과 없음"') in btn.group(0)


def test_app_js_news_panel_contract(client):
    js = client.get("/static/app.js").text
    assert '"/api/news"' in js and '"/api/news/override"' in js
    assert re.search(r"/\^https\?:\\/\\//i", js)  # http(s):// 로 시작할 때만 링크 (대소문자 무시)
    assert 'target="_blank" rel="noopener noreferrer"' in js
    assert "foldNews" in js
    # HTML 로 들어가는 파일 유래 문자열은 esc() 를 거친다 - 템플릿에 제목·요약·출처·주소가 맨몸으로 들어가지 않는다
    for raw in ("${ev.title}", "${ev.summary}", "${x.title}", "${x.source}", "${x.url}", "${ev.why}", "${a.why}",
                "${ev.id}", "${n.reason}</"):
        assert raw not in js, raw
    assert "esc(ev.title)" in js and "esc(ev.summary)" in js and "esc(x.source)" in js
    assert "satellites" in js  # 자산배분 표가 위성 행을 낸다


@pytest.mark.skipif(shutil.which("node") is None, reason="node 가 없어 화면 코드를 돌려 보지 못함")
def test_news_panel_js_renders_safely():
    """app.js 의 뉴스 칸을 가짜 DOM 에서 돌린다 - 제목·요약·이유·출처의 태그는 글자로, javascript: 주소는 링크 아님, 막대 위치."""
    here = Path(__file__).parent
    r = subprocess.run(["node", str(here / "js" / "news_panel_check.js"), str(here.parent / "dashboard" / "static" / "app.js")],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.strip() == "OK"


def test_news_css_has_no_inline_style_dependency(client):
    css = client.get("/static/app.css").text
    for cls in (".news-bar", ".news-badge"):
        assert cls in css


# ---- 뉴스 자동 분석 (대시보드 연결) ---------------------------------------------------------------


def _fake_auto(monkeypatch, tick=None):
    """news_auto.AUTO 를 tick·stop 호출을 기록하는 가짜로 바꾼다."""
    from strategy_builder.runtime import news_auto

    class Fake:
        def __init__(self) -> None:
            self.ticks: list = []
            self.stops = 0

        def tick(self, enabled: bool):
            self.ticks.append(enabled)
            if tick is not None:
                tick(self)
            return news_auto.AutoStatus(enabled, news_auto.IDLE, 0, None, None, "")

        def status(self, enabled: bool):
            return news_auto.AutoStatus(enabled, news_auto.IDLE, 0, None, None, "")

        def stop(self) -> None:
            self.stops += 1

    fake = Fake()
    monkeypatch.setattr(news_auto, "AUTO", fake)
    monkeypatch.setattr(news_auto, "CHECK_SEC", 0.01)
    return fake


def test_news_api_auto_off_for_demo_default(client):
    a = client.get("/api/news").json()["auto"]
    assert (a["enabled"], a["state"], a["state_label"], a["max_attempts"]) == (False, "off", "꺼짐", 2)
    assert a["started_at"] is None and a["finished_at"] is None


def test_news_api_auto_from_runner(client, monkeypatch):
    from datetime import timedelta

    from strategy_builder.runtime import news_auto
    from strategy_builder.strategies.news import SEOUL

    t0 = datetime(2026, 11, 27, 9, 10, tzinfo=SEOUL)
    fake = _fake_auto(monkeypatch)
    seen: list = []

    def status(enabled: bool):
        seen.append(enabled)
        return news_auto.AutoStatus(enabled, news_auto.RUNNING, 1, t0, t0 + timedelta(minutes=3),
                                    "09:10 시작, 실행 중 (1/2)")

    fake.status = status
    a = client.get("/api/news").json()["auto"]
    assert a["state"] == "running" and a["state_label"] == "실행 중" and a["attempts"] == 1
    assert a["started_at"] == t0.isoformat() and a["finished_at"] == (t0 + timedelta(minutes=3)).isoformat()
    assert a["message"] == "09:10 시작, 실행 중 (1/2)"
    assert a["enabled"] is False and seen == [False]  # 모의 기본 news_auto 꺼짐 -> AND 가 False


def test_news_api_survives_auto_status_error(client, monkeypatch, caplog):
    """AUTO.status 가 예외를 내도 /api/news 는 200 이고 자동 분석 칸은 대체 값 (로그에 남김)."""
    fake = _fake_auto(monkeypatch)

    def status(enabled: bool):
        raise RuntimeError("bad state")

    fake.status = status
    with caplog.at_level("ERROR"):
        r = client.get("/api/news")
    assert r.status_code == 200
    a = r.json()["auto"]
    assert (a["state"], a["state_label"], a["attempts"], a["message"]) == ("idle", "오늘 없음", 0, "자동 분석 상태를 읽지 못함")
    assert a["started_at"] is None and a["max_attempts"] == 2
    assert "bad state" in caplog.text


def test_news_api_auto_enabled_needs_both_settings(real_client, monkeypatch):  # noqa: F811
    from strategy_builder.runtime import news_auto

    fake = _fake_auto(monkeypatch)
    seen: list = []

    def status(enabled: bool):
        seen.append(enabled)
        return news_auto.AutoStatus(enabled, news_auto.WAITING, 0, None, None,
                                    f"실패 {Path.home()}/x.log")

    fake.status = status
    a = real_client.get("/api/news").json()["auto"]
    assert a["enabled"] is True and seen == [True]
    assert Path.home().name not in a["message"]  # _public_text 로 경로를 가린다
    body = {**_settings(real_client), "news_auto": False}
    assert real_client.put("/api/settings", json=body).status_code == 200
    assert real_client.get("/api/news").json()["auto"]["enabled"] is False


def test_lifespan_ticks_and_stops(real_client, monkeypatch):  # noqa: F811
    import time

    fake = _fake_auto(monkeypatch)
    # real_client 의 lifespan 은 가짜 설치 전에 이미 시작됐으므로, 새 컨텍스트로 다시 띄운다
    from dashboard.app import app
    from tests.conftest import dashboard_client

    with dashboard_client(app):
        deadline = time.monotonic() + 3
        while not fake.ticks and time.monotonic() < deadline:
            time.sleep(0.01)
        assert True in fake.ticks  # 실전 기본: news_auto·news_enabled 둘 다 켜짐
        assert fake.stops == 0
    assert fake.stops == 1


def test_news_auto_loop_survives_tick_error(real_client, monkeypatch, caplog):  # noqa: F811
    import logging
    import time

    def boom(f) -> None:
        if len(f.ticks) == 1:
            raise RuntimeError("tick 오류")

    fake = _fake_auto(monkeypatch, tick=boom)
    from dashboard.app import app
    from tests.conftest import dashboard_client

    with caplog.at_level(logging.ERROR), dashboard_client(app):
        deadline = time.monotonic() + 3
        while len(fake.ticks) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
    assert len(fake.ticks) >= 3  # 오류 뒤에도 계속 돈다
    errs = [r for r in caplog.records if "뉴스 자동 분석" in r.getMessage() and r.exc_info]
    assert len(errs) == 1


def test_lifespan_stop_error_is_only_logged(real_client, monkeypatch, caplog):  # noqa: F811
    import logging

    fake = _fake_auto(monkeypatch)

    def bad_stop() -> None:
        raise RuntimeError("stop 오류")

    fake.stop = bad_stop
    from dashboard.app import app
    from tests.conftest import dashboard_client

    with caplog.at_level(logging.ERROR), dashboard_client(app):
        pass
    assert any("뉴스 자동 분석 종료 처리 실패" in r.getMessage() for r in caplog.records)


def test_tests_never_spawn_real_cli():
    from strategy_builder.runtime import news_auto

    st = news_auto.AUTO.tick(True)
    assert st.state == news_auto.IDLE and not st.start  # 토요일 고정 시계
    with pytest.raises(AssertionError, match="실제 Claude Code CLI"):
        news_auto.AUTO._spawn(["claude"], Path("."), {}, Path("x.log"))


def test_news_panel_shows_auto_line():
    root = Path(__file__).resolve().parents[1] / "dashboard" / "static"
    assert 'id="newsAuto"' in (root / "index.html").read_text(encoding="utf-8")
    assert "자동 분석: " in (root / "app.js").read_text(encoding="utf-8")
