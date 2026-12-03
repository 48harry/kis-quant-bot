
import main
from strategy_builder.core import data_fetcher
from strategy_builder.runtime import BotSettings
from strategy_builder.runtime.settings import KNOWN_INVERSE_PAIRS, MAX_WATCHLIST
from strategy_builder.runtime.universe import ETF_CATALOG, EXCLUDED_NAME_PATTERN, catalog_codes
from tests.conftest import FakeResp


def test_catalog_twenty_unique_and_no_leverage():
    codes = catalog_codes()
    assert len(codes) == 20 and len(set(codes)) == 20
    assert all(len(c) == 6 for c in codes)
    for item in ETF_CATALOG:
        assert not EXCLUDED_NAME_PATTERN.search(item.name), item.name
        assert "레버리지" not in item.name and "2X" not in item.name.upper()


def test_catalog_includes_both_sides_of_known_inverse_pairs():
    codes = set(catalog_codes())
    for a, b in KNOWN_INVERSE_PAIRS.items():
        assert a in codes and b in codes
    s = BotSettings.from_dict({"watchlist": {c.code: c.name for c in ETF_CATALOG[:5]}})
    assert s.effective_pairs()["069500"] == "114800"  # 고르면 자동 짝


def test_catalog_has_requested_sectors():
    cats = {i.category for i in ETF_CATALOG}
    assert {"반도체", "조선", "방산", "2차전지"} <= cats


def test_current_price_includes_trade_value(fake_ka):
    fake_ka._state["responder"] = lambda url, tr, params: FakeResp(
        ok=True, output={"stck_prpr": "14,245", "prdy_ctrt": "0.5", "acml_vol": "100", "acml_tr_pbmn": "150000000000"})
    q = data_fetcher.get_current_price("229200", "demo")
    assert q["price"] == 14245 and q["trade_value"] == 150_000_000_000


def test_universe_api(client):
    r = client.get("/api/universe").json()
    assert [i["code"] for i in r["items"]] == catalog_codes() and r["max_watchlist"] == MAX_WATCHLIST


def test_universe_quotes_cached(client, monkeypatch):
    import dashboard.controller as ctrl

    calls = []

    async def noauth(self):
        return None

    monkeypatch.setattr(ctrl.BotController, "_ensure_auth", noauth)
    monkeypatch.setattr(data_fetcher, "get_current_price",
                        lambda code, env: calls.append(code) or {"price": 1000, "change_rate": 0.1,
                                                                 "trade_value": 5e9, "volume": 10})
    q = client.get("/api/universe/quotes").json()
    assert set(q["quotes"]) == set(catalog_codes()) and len(calls) == 20
    client.get("/api/universe/quotes")  # 60초 캐시
    assert len(calls) == 20
    client.get("/api/universe/quotes?force=1")
    assert len(calls) == 40


def test_save_selected_catalog_items(client):
    body = client.get("/api/settings").json()["settings"]
    body["watchlist"] = {"091160": "KODEX 반도체", "466920": "SOL 조선TOP3플러스"}
    body["pairs"] = {}
    assert client.put("/api/settings", json=body).status_code == 200
    assert main.WATCHLIST == body["watchlist"]
    body["watchlist"] = {c: c for c in catalog_codes()[:MAX_WATCHLIST + 1]}
    assert client.put("/api/settings", json=body).status_code == 400
