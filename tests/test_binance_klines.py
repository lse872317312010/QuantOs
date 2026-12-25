"""Exercise both real SDK decoders without any public network access."""

import asyncio
import json
from contextlib import aclosing
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from aiohttp import web
from aiohttp.test_utils import TestServer
from binance_common import websocket
from binance_sdk_spot import spot
from binance_sdk_spot.websocket_streams.models import KlineResponse

from bstocks_alpha import klines

SYMBOL = "TESTUSDT"
STREAM = "testusdt@kline_1m"
# Cross the repeated 1 a.m. in New York on an exchange UTC timeline.
OPEN = int(datetime(2026, 11, 1, 6, tzinfo=UTC).timestamp()) * 1000
CLOSE = OPEN + 59_999


def row(t, volume="2.75"):
    return [t, "100", "105", "98", "104", volume, t + 59_999, "280", 8, "1", "101", "0"]


def rest(monkeypatch, rows, cutoff=CLOSE):
    calls = []

    def request(session, method, url, params, headers, **kwargs):
        path = urlsplit(url).path
        # The unsigned SDK client may set an empty X-MBX-APIKEY header.
        assert method == "GET" and not headers.get("X-MBX-APIKEY")
        calls.append((path, parse_qs(params)))
        payload = {"/api/v3/time": {"serverTime": cutoff}, "/api/v3/klines": rows}[path]
        return SimpleNamespace(text=json.dumps(payload), status_code=200, headers={})

    monkeypatch.setattr(requests.Session, "request", request)
    monkeypatch.setattr(klines, "_now_ms", lambda: CLOSE + 2000)
    return calls


@pytest.mark.parametrize("offset, closed", [(-1, False), (0, False), (1, True)])
def test_history_uses_pre_request_exchange_cutoff_and_base_volume(monkeypatch, offset, closed):
    cutoff = CLOSE + offset
    calls = rest(monkeypatch, [row(OPEN - 60_000), row(OPEN, "0.00000000")], cutoff)
    first, last = klines.history(SYMBOL, "1m", 2)
    assert calls == [
        ("/api/v3/time", {}),
        ("/api/v3/klines", {
            "symbol": [SYMBOL], "interval": ["1m"], "limit": ["2"], "endTime": [str(cutoff)],
        }),
    ]
    assert first.closed and first.volume == 2.75
    assert first.close_ms + 1 == last.open_ms == OPEN
    assert last.closed is closed and last.as_of_ms == cutoff
    assert last.received_ms == CLOSE + 2000 and last.close_ms == CLOSE
    assert (last.open, last.high, last.low, last.close, last.volume) == (100, 105, 98, 104, 0)


@pytest.mark.parametrize("bad", [True, str(CLOSE), float(CLOSE), None, -1, CLOSE + 2001])
def test_bad_server_clock_prevents_history_request(monkeypatch, bad):
    calls = rest(monkeypatch, [row(OPEN)], bad)
    with pytest.raises(ValueError):
        klines.history(SYMBOL, "1m", 1)
    assert calls == [("/api/v3/time", {})]


@pytest.mark.parametrize("rows", [
    [], [row(OPEN)[:-1]], [row(OPEN), row(OPEN)], [row(OPEN - 120_000), row(OPEN)],
    [row(OPEN + 60_000)], [row(OPEN, "NaN")], [row(OPEN, "10_0")], [row(OPEN, False)],
])
def test_history_rejects_gaps_invalid_or_future_bars(monkeypatch, rows):
    rest(monkeypatch, rows)
    with pytest.raises(ValueError):
        klines.history(SYMBOL, "1m", 2)


def test_invalid_selection_never_reaches_network(monkeypatch):
    monkeypatch.setattr(klines, "public_spot_client", lambda **kw: pytest.fail("unexpected REST"))
    monkeypatch.setattr(klines, "Spot", lambda **kw: pytest.fail("unexpected WS"))
    for args in [(SYMBOL, "1m", True), (SYMBOL, "1m", 1001), ("OTHER", "1m", 1)]:
        with pytest.raises(ValueError):
            klines.history(*args)
    with pytest.raises(ValueError):
        asyncio.run(anext(klines.updates(SYMBOL, "1M")))


def event(**fields):
    return {
        "e": "kline", "s": SYMBOL, "E": CLOSE + 32,
        "k": {"t": OPEN, "T": CLOSE, "s": SYMBOL, "i": "1m", "o": "101", "c": "103",
              "l": "95", "h": "110", "v": "2.75", "x": True, "q": "281", **fields},
    }


@pytest.mark.parametrize("changes, fields", [
    ({"e": "aggTrade"}, {}), ({"s": "OTHERUSDT"}, {}), ({"E": CLOSE + 1001}, {}),
    ({"E": CLOSE - 1}, {}), ({"k": None}, {}), ({}, {"s": "OTHERUSDT"}),
    ({}, {"i": "1h"}), ({}, {"x": None}), ({}, {"T": CLOSE + 1}),
    ({}, {"v": "-1"}), ({}, {"h": "98"}), ({}, {"o": None}),
])
def test_invalid_stream_payload_is_not_a_candle(monkeypatch, changes, fields):
    monkeypatch.setattr(klines, "_now_ms", lambda: CLOSE + 1000)
    payload = KlineResponse.model_validate_json(json.dumps(event(**fields) | changes))
    with pytest.raises(ValueError):
        klines._decode(payload, SYMBOL, "1m")


@pytest.mark.parametrize("scenario", [
    "ticks", "cancel", "closed", "replace", "wrong_list", "wrong_symbol", "bad_flag",
    "silent", "no_heartbeat", "overflow", "list_error", "closed_after_tick", "cancel_after_tick",
])
def test_sdk_stream_clears_one_session_on_completion_or_failure(monkeypatch, scenario):
    monkeypatch.setattr(klines, "_now_ms", lambda: CLOSE + 1000)
    monkeypatch.setattr(websocket, "SUBSCRIBE_MESSAGE_DELAY_SECONDS", 0)
    delivered = []
    sessions = []
    lifecycle = []
    cleanup = klines._close_streams

    async def observe_cleanup(streams):
        lifecycle.append("cleanup")
        await cleanup(streams)

    monkeypatch.setattr(klines, "_close_streams", observe_cleanup)
    listed = asyncio.Event()
    release = asyncio.Event()

    async def serve(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for frame in ws:
            command = frame.json()
            delivered.append(command["method"])
            if command["method"] == "SUBSCRIBE":
                assert command["params"] == [STREAM]
                await ws.send_json({"id": command["id"], "result": None})
                continue
            assert command["method"] == "LIST_SUBSCRIPTIONS"
            listed.set()
            if scenario == "closed":
                await ws.close()
                break
            if scenario == "replace":
                await ws.send_json({"event": {"e": "serverShutdown"}})
                continue
            if scenario == "cancel":
                continue
            if scenario == "list_error":
                await ws.send_json({"id": command["id"], "error": {"msg": "upstream-detail"}})
                continue
            # Test in-flight candles arriving *before* the ordered control reply.
            candles = {
                "ticks": [event(v="1.25", x=False) | {"E": OPEN + 8}, event()],
                "overflow": [event()] * 12,
                "wrong_symbol": [event(s="OTHERUSDT")],
                "bad_flag": [event(x="false")],
                "wrong_list": [event()],
                "closed_after_tick": [event()],
                "cancel_after_tick": [event()],
            }.get(scenario, [])
            for candle in candles:
                await ws.send_json({"stream": STREAM, "data": candle})
            result = [] if scenario == "wrong_list" else [STREAM]
            await ws.send_json({"id": command["id"], "result": result})
            if scenario == "silent":
                # A quiet period can outlast the transport timeout with heartbeats.
                for _ in range(7):
                    await asyncio.sleep(0.1)
                    await ws.ping()
                await ws.send_json({"stream": STREAM, "data": event()})
            if scenario == "closed_after_tick":
                await release.wait()
                await ws.close()
                break
        return ws

    def client(**kwargs):
        real = spot.Spot(**kwargs)
        sessions.append(real.websocket_streams)
        return real

    async def exercise():
        app = web.Application()
        app.router.add_get("/stream", serve)
        async with TestServer(app) as server, asyncio.timeout(4):
            url = str(server.make_url("/stream")).replace("http:", "ws:")
            monkeypatch.setattr(spot, "SPOT_WS_STREAMS_PROD_URL", url)
            monkeypatch.setattr(klines, "Spot", client)
            feed = klines.updates(SYMBOL, "1m", on_stop=lambda: lifecycle.append("retired"))
            async with aclosing(feed) as candles:
                if scenario == "ticks":
                    partial, final = await anext(candles), await anext(candles)
                    assert not partial.closed and final.closed
                    assert partial.open_ms == final.open_ms == OPEN
                    assert (partial.volume, final.volume) == (1.25, 2.75)
                    assert final.as_of_ms == CLOSE + 32 and final.received_ms == CLOSE + 1000
                    assert (final.open, final.high, final.low, final.close) == (101, 110, 95, 103)
                elif scenario == "closed_after_tick":
                    assert (await anext(candles)).closed
                    release.set()
                    with pytest.raises(ConnectionError):
                        await anext(candles)
                elif scenario in ("cancel", "cancel_after_tick"):
                    if scenario == "cancel_after_tick":
                        assert (await anext(candles)).closed
                    pending = asyncio.create_task(anext(candles))
                    await listed.wait()
                    await asyncio.sleep(0)  # Let anext enter its next wait before cancellation.
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                elif scenario == "silent":
                    monkeypatch.setattr(klines, "_TRANSPORT_SECONDS", 0.5)
                    assert (await anext(candles)).closed
                elif scenario == "no_heartbeat":
                    monkeypatch.setattr(klines, "_TRANSPORT_SECONDS", 0.1)
                    with pytest.raises(TimeoutError):
                        await anext(candles)
                else:
                    expected = ValueError if scenario == "wrong_symbol" else ConnectionError
                    with pytest.raises(expected) as failure:
                        await anext(candles)
                    assert "upstream-detail" not in str(failure.value)

    asyncio.run(exercise())
    assert lifecycle == ["retired", "cleanup"]
    assert delivered == ["SUBSCRIBE", "LIST_SUBSCRIPTIONS"]
    assert len(sessions) == 1 and sessions[0].session is None and not sessions[0].connections
