"""Exercise an SDK replacement that outlives the collection which requested it."""

import asyncio
import csv
import json
import time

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
                with pytest.raises(ConnectionError, match="reconnect"):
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
    assert not any(line.startswith("sample=") for line in first)

    def events(lines):
        return [line.split()[0] for line in lines if line.startswith("ws_event=")]

    start = ["ws_event=connect_requested", "ws_event=open"]
    assert events(first) == [*start, "ws_event=reconnect", "ws_event=cleanup_requested"]
    assert events(second) == [*start, "ws_event=cleanup_requested", "ws_event=close"]


@pytest.mark.parametrize("replace", [False, True], ids=["message_error", "replacement"])
def test_only_the_confirmed_connection_can_keep_sampling(replace, monkeypatch, tmp_path, capsys):
    instrument = BStockInstrument("SPYBUSDT", "SPYB", "USDT", "TRADING", 2)
    monkeypatch.setattr(streaming, "discover_bstocks", lambda **_: [instrument])
    output = tmp_path / "samples.csv"
    saved = {key: asyncio.Event() for key in (42, 43)}
    append = streaming.append_snapshot_csv

    def record(rows, path):
        count = append(rows, path)
        if rows:
            saved[rows[0].book_update_id].set()
        return count

    monkeypatch.setattr(streaming, "append_snapshot_csv", record)

    async def serve(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        active = []
        async for message in ws:
            data = message.json()
            if data["method"] == "SUBSCRIBE":
                active.extend(data["params"])
                await ws.send_json({"id": data["id"], "result": None})
                continue
            await ws.send_json({"id": data["id"], "result": active})
            for key in (42, 43):
                await ws.send_json({"stream": "spybusdt@bookTicker", "data": {
                    "s": "SPYBUSDT", "u": key, "b": "99", "B": "1", "a": "99.01", "A": "1",
                }})
                await ws.send_json({"stream": "spybusdt@referencePrice", "data": {
                    "s": "SPYBUSDT", "e": "referencePrice", "r": "100",
                    "t": time.time_ns() // 1_000_000,
                }})
                await saved[key].wait()
                if key == 42:
                    # A malformed message raises an SDK error on a still usable connection.
                    await ws.send_str("[]")
                    if replace:
                        await ws.send_json({"event": {"e": "serverShutdown"}})
                        break
            await ws.close()
        return ws

    async def run():
        app = web.Application()
        app.router.add_get("/stream", serve)
        async with TestServer(app) as server, asyncio.timeout(7):
            url = str(server.make_url("/stream")).replace("http:", "ws:")
            monkeypatch.setenv("STREAM_URL", url)
            reason = "reconnect" if replace else "closed during collection"
            with pytest.raises(ConnectionError, match=reason):
                await streaming.collect_stream(
                    csv_path=str(output), duration_seconds=1,
                    sample_seconds=0.05, subscription_delay_seconds=0.25,
                )

    asyncio.run(run())
    lines = capsys.readouterr().out.splitlines()
    labels = [line.split()[0] for line in lines]
    stop = labels.index("ws_event=reconnect" if replace else "ws_event=close")
    assert labels.index("ws_event=error") < stop < labels.index("ws_event=cleanup_requested")
    assert not any(line.startswith("sample=") for line in lines[stop:])
    with output.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert {int(row["book_update_id"]) for row in rows} == ({42} if replace else {42, 43})
    assert {float(row["bid"]) for row in rows} == {99.0}


def test_cancelling_shutdown_waits_for_sdk_cleanup(monkeypatch, tmp_path, capsys):
    """Cancel after the peer sees our CLOSE but before it sends the reply."""
    instrument = BStockInstrument("SPYBUSDT", "SPYB", "USDT", "TRADING", 2)
    monkeypatch.setattr(streaming, "discover_bstocks", lambda **_: [instrument])
    spot = streaming.Spot
    clients = []
    closing, reply = asyncio.Event(), asyncio.Event()

    def client(*, config_ws_streams):
        instance = spot(config_ws_streams=config_ws_streams)
        clients.append(instance.websocket_streams)
        return instance

    monkeypatch.setattr(streaming, "Spot", client)

    async def serve(request):
        ws = web.WebSocketResponse(autoclose=False)
        await ws.prepare(request)
        active = []
        async for message in ws:
            data = message.json()
            if data["method"] == "SUBSCRIBE":
                active.extend(data["params"])
                await ws.send_json({"id": data["id"], "result": None})
                continue
            await ws.send_json({"id": data["id"], "result": active})
            await ws.send_json({"event": {"e": "serverShutdown"}})
            break
        message = await ws.receive()
        assert message.type == web.WSMsgType.CLOSE
        closing.set()
        await reply.wait()
        await ws.close()
        return ws

    async def run():
        app = web.Application()
        app.router.add_get("/stream", serve)
        async with TestServer(app) as server, asyncio.timeout(10):
            url = str(server.make_url("/stream")).replace("http:", "ws:")
            monkeypatch.setenv("STREAM_URL", url)
            task = asyncio.create_task(streaming.collect_stream(
                csv_path=str(tmp_path / "samples.csv"), duration_seconds=30,
                subscription_delay_seconds=0.25,
            ))
            try:
                await closing.wait()
                streams, = clients
                session = streams.session
                assert session is not None and not session.closed
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
                await asyncio.sleep(0)
                reply.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert session.closed and not streams.connections
            finally:
                reply.set()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                for streams in clients:
                    if streams.session is not None:
                        await streams.close_connection(close_session=True)

    asyncio.run(run())
    lines = capsys.readouterr().out.splitlines()
    assert sum(line.startswith("ws_event=cleanup_requested ") for line in lines) == 1
    assert not any(line.startswith("sample=") for line in lines)


def test_cleanup_still_closes_the_session_if_logging_fails(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    instrument = BStockInstrument("SPYBUSDT", "SPYB", "USDT", "TRADING", 2)
    monkeypatch.setattr(streaming, "discover_bstocks", lambda **_: [instrument])
    streams = SimpleNamespace(
        create_connection=AsyncMock(return_value=None), close_connection=AsyncMock(),
    )
    monkeypatch.setattr(streaming, "Spot", lambda **_: SimpleNamespace(websocket_streams=streams))

    def log(event, *_):
        if event == "cleanup_requested":
            raise BrokenPipeError("output closed")

    monkeypatch.setattr(streaming, "_transport_event", log)
    with pytest.raises(BrokenPipeError):
        asyncio.run(streaming.collect_stream(csv_path=str(tmp_path / "samples.csv")))
    streams.close_connection.assert_awaited_once_with(close_session=True)
