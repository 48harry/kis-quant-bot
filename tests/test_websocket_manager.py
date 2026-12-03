import asyncio

from strategy_builder.core import data_fetcher
from strategy_builder.core.websocket_manager import OrderbookWebSocketManager


class Collector:
    def __init__(self):
        self.received = []

    async def send_json(self, data):
        self.received.append(data)


class Broken:
    async def send_json(self, data):
        raise RuntimeError("client gone")


def fake_orderbook(stock_code, env_dv="real"):
    return {"current_price": 41000, "ask_prices": [41050], "ask_volumes": [1],
            "bid_prices": [40950], "bid_volumes": [1], "total_ask_volume": 1, "total_bid_volume": 1}


def test_polling_delivers_payload_and_drops_broken_clients(monkeypatch):
    monkeypatch.setattr(data_fetcher, "get_orderbook", fake_orderbook)

    async def run():
        mgr = OrderbookWebSocketManager(env_dv="demo", poll_interval=0.01)
        good, bad = Collector(), Broken()
        await mgr.subscribe_orderbook("069500", good)  # start 전에 구독해도 됨
        await mgr.start()
        await mgr.subscribe_orderbook("069500", bad)
        await asyncio.sleep(0.15)
        assert bad not in mgr.subscriptions["069500"]
        await mgr.unsubscribe_orderbook("069500", good)
        assert "069500" not in mgr.subscriptions and "069500" not in mgr.polling_tasks
        await mgr.stop()
        return good.received

    received = asyncio.run(run())
    assert received and received[0]["type"] == "orderbook"
    assert received[0]["data"]["current_price"] == 41000
    assert received[0]["stock_code"] == "069500"


def test_stop_cancels_all_tasks(monkeypatch):
    monkeypatch.setattr(data_fetcher, "get_orderbook", fake_orderbook)

    async def run():
        mgr = OrderbookWebSocketManager(poll_interval=0.01)
        await mgr.start()
        await mgr.subscribe_orderbook("069500", Collector())
        await mgr.subscribe_orderbook("005930", Collector())
        tasks = list(mgr.polling_tasks.values())
        await mgr.stop()
        return tasks, mgr

    tasks, mgr = asyncio.run(run())
    assert all(t.done() for t in tasks)
    assert not mgr.running and not mgr.subscriptions
