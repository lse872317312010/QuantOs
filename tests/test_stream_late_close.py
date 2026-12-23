"""Exercise an SDK replacement that outlives the collection which requested it."""

import asyncio
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from bstocks_alpha import streaming
from bstocks_alpha.universe import BStockInstrument


@pytest.mark.parametrize("cancel", [False, True])
def test_delayed_close_cannot_enter_next_collection(cancel, monkeypatch, tmp_path, capsys):
    instrument = BStockInstrument("SPYBUSDT", "SPYB", "USDT", "TRADING", 2)
    monkeypatch.setattr(streaming, "discover_bstocks", lambda **_: [instrument])
    spot = streaming.Spot
    clients, peers = [], []
    reconnecting = asyncio.Event()
    first_closed = asyncio.Event()

    def client(*, config_ws_streams):
        config_ws_streams.reconnect_delay = 750  # milliseconds
        instance = spot(config_ws_streams=config_ws_streams)
        clients.append(instance.websocket_streams)
        return instance

    monkeypatch.setattr(streaming, "Spot", client)

    async def serve(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        first = not peers
        peers.append(ws)
        active = []
        async for message in ws:
            data = message.json()
            if data["method"] == "SUBSCRIBE":
                active.extend(data["params"])
                await ws.send_json({"id": data["id"], "result": None})
                continue
            await ws.send_json({"id": data["id"], "result": active})
            if first:
                # Independent listeners must keep receiving the real SDK events.
                clients[0].on_connection("reconnect", reconnecting.set)
                clients[0].on_connection("close", first_closed.set)
                await ws.send_json({"stream": "spybusdt@bookTicker", "data": {
                    "s": "SPYBUSDT", "u": 42, "b": "99", "B": "1", "a": "100", "A": "1",
                }})
                await ws.send_json({"event": {"e": "serverShutdown"}})
        return ws

    async def collect(duration):
        await streaming.collect_stream(
            csv_path=str(tmp_path / "samples.csv"), duration_seconds=duration,
            sample_seconds=0.05, subscription_delay_seconds=0.25,
        )

    async def run():
        app = web.Application()
        app.router.add_get("/stream", serve)
        async with TestServer(app) as server, asyncio.timeout(10):
            url = str(server.make_url("/stream")).replace("http:", "ws:")
            monkeypatch.setenv("STREAM_URL", url)
            if cancel:
                task = asyncio.create_task(collect(30))
                await reconnecting.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                await collect(0.05)
            assert reconnecting.is_set() and not first_closed.is_set()
            assert peers[0].closed
            first = capsys.readouterr().out.splitlines()
            await collect(0.05)
            await first_closed.wait()
            return first, capsys.readouterr().out.splitlines()

    first, second = asyncio.run(run())
    assert len(peers) == 2 and all(ws.closed for ws in peers)
    quality, = [line for line in first if line.startswith("ws_quality=")]
    assert json.loads(quality.split("=", 1)[1])["book"] == {"accepted": 1}
    assert not any(line.startswith("ws_quality=") for line in second)

    def events(lines):
        return [line.split()[0] for line in lines if line.startswith("ws_event=")]

    start = ["ws_event=connect_requested", "ws_event=open"]
    assert events(first) == [*start, "ws_event=reconnect", "ws_event=cleanup_requested"]
    assert events(second) == [*start, "ws_event=cleanup_requested", "ws_event=close"]
