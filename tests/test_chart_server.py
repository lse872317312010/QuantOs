"""Loopback UI and replay contract. No credentials or external network needed."""

import asyncio
import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
import requests
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from binance_sdk_spot import spot

from quantos.chart import server
from quantos.chart.candles import Candle

STREAM = "/api/stream?symbol=BTCUSDT&interval=1m"
REPLAY = "/api/replay"
PARAMS = {"fast": 1, "slow": 2, "cash": 1000, "units": 1, "fee_bps": 5, "slip_bps": 2}


def history(symbol, interval, limit):
    assert (symbol, interval, limit) == ("BTCUSDT", "1m", 300)
    return [
        Candle(
            symbol=symbol,
            interval=interval,
            open_ms=i * 60_000,
            close_ms=i * 60_000 + 59_999,
            open=100,
            high=110,
            low=93,
            close=100 + i,
            volume=5,
            closed=i < 4,
            as_of_ms=241_000,
            received_ms=241_100,
        )
        for i in range(5)
    ]


async def read_event(response):
    event = await asyncio.wait_for(response.content.readuntil(b"\n\n"), timeout=4)
    assert event.startswith(b"data: ")
    return json.loads(event[6:])


def test_assets_are_local_and_only_same_origin_can_start_work(monkeypatch):
    def no_feed(*args):
        pytest.fail("invalid request opened a feed")

    monkeypatch.setattr(server, "history", no_feed)

    async def exercise():
        app = server.create_app(symbol="ETHUSDT", interval="1h")
        async with TestClient(TestServer(app)) as client:
            home = await client.get("/")
            assert (
                home.status == 200
                and "script-src 'self'" in home.headers["Content-Security-Policy"]
            )
            html = await home.text()
            assert 'data-symbol="ETHUSDT" data-initial="1h"' in html
            assert (
                'src="/lightweight-charts.js"' in html
                and 'href="https://www.tradingview.com/"' in html
            )
            bundle = await client.get("/lightweight-charts.js")
            assert hashlib.sha256(await bundle.read()).hexdigest() == (
                "c46c8cf0ece6dbb2c827220ac3c4f530b839766b3f87ec604c6e4a4587f48cbd"
            )
            for url in ("/NOTICE", "/LICENSE", "/fancy-canvas-LICENSE"):
                license_file = await client.get(url)
                assert license_file.content_type == "text/plain" and await license_file.text()
            assert (await client.get("/server.py")).status == 404
            for header in (
                {"Host": "outside.example"},
                {"Origin": "http://127.0.0.1:1"},
                {"Sec-Fetch-Site": "cross-site"},
            ):
                assert (await client.get(STREAM, headers=header)).status == 403
                assert (await client.post(REPLAY, json=PARAMS, headers=header)).status == 403
            assert (await client.get(STREAM.replace("BTCUSDT", "ETHBTC"))).status == 400
            assert (await client.get(STREAM.replace("1m", "1s"))).status == 400
            assert (await client.post(REPLAY, data="payload")).status == 415
            assert (await client.post(REPLAY, json={"lots": "a" * 4096})).status == 413

    asyncio.run(exercise())


def test_same_bar_updates_preserve_replay_but_utc_finals_expire_it(monkeypatch):
    async def exercise():
        ticks = asyncio.Queue()
        closed = asyncio.Event()

        async def updates(symbol, interval, *, use_wss_proxy, on_stop):
            assert (symbol, interval, use_wss_proxy) == ("BTCUSDT", "1m", False)
            try:
                while True:
                    yield await ticks.get()
            finally:
                on_stop()
                closed.set()

        monkeypatch.setattr(server, "history", history)
        monkeypatch.setattr(server, "updates", updates)
        monkeypatch.setattr(server, "MAX_STREAMS", 1)
        async with TestClient(TestServer(server.create_app())) as client:
            feed = await client.get(STREAM)
            assert (
                feed.content_type == "text/event-stream"
                and feed.headers["Cache-Control"] == "no-store"
            )
            snap = await read_event(feed)
            assert snap["kind"] == "snapshot" and len(snap["bars"]) == 5
            assert (await client.get(STREAM)).status == 429
            live = history("BTCUSDT", "1m", 300)[-1]
            await ticks.put(replace(live, volume=7, as_of_ms=241_050))
            tick = await read_event(feed)
            assert tick["id"] == snap["id"] and tick["bar"]["volume"] == 7
            body = PARAMS | {"id": snap["id"]}
            for extra in ({"prices": []}, {"fast": True}, {"fee_bps": "5"}):
                assert (await client.post(REPLAY, json=body | extra)).status == 400
            assert (await client.post(REPLAY, json=body | {"fast": 2})).status == 422
            replay = await client.post(REPLAY, json=body)
            result = await replay.json()
            assert replay.status == 200 and result["engine"] == "backtrader"
            assert result["chart"]["base_volumes"] == [5] * 4
            assert result["chart"]["closed_count"] == len(result["timestamps"]) == 4
            assert len(result["chart"]["ohlc_csv"].splitlines()) == 5
            final = replace(live, volume=9, closed=True, as_of_ms=300_001, received_ms=300_002)
            await ticks.put(final)
            seal = await read_event(feed)
            assert seal["id"] != snap["id"] and seal["bar"]["closed"]
            assert (await client.post(REPLAY, json=body)).status == 409
            body["id"] = seal["id"]
            replay = await client.post(REPLAY, json=body)
            assert (await replay.json())["chart"]["base_volumes"] == [5] * 4 + [9]
            feed.close()
            await asyncio.wait_for(closed.wait(), timeout=2)
            assert (await client.post(REPLAY, json=body)).status == 409

    asyncio.run(exercise())


@pytest.mark.parametrize("reason", ["revision", "timeout", "late-tick", "late-final"])
def test_disputed_or_timed_out_view_cannot_be_replayed(monkeypatch, reason):
    async def exercise():
        draining, release = asyncio.Event(), asyncio.Event()

        async def updates(*args, **kwargs):
            try:
                if reason == "timeout":
                    await asyncio.Event().wait()
                if reason.startswith("late-"):
                    last = history("BTCUSDT", "1m", 300)[-1]
                    final = reason == "late-final"
                    yield replace(
                        last,
                        closed=final,
                        as_of_ms=300_002 if final else 241_200,
                        received_ms=375_001,
                    )
                    pytest.fail("obsolete event was not rejected")
                prior = history("BTCUSDT", "1m", 300)[-2]
                yield replace(prior, close=99, as_of_ms=241_090)
            finally:
                draining.set()
                if reason == "revision":
                    await release.wait()

        monkeypatch.setattr(server, "history", history)
        monkeypatch.setattr(server, "updates", updates)
        if reason == "timeout":
            monkeypatch.setattr(server.Window, "wait_ms", property(lambda self: 50))
        async with TestClient(TestServer(server.create_app())) as client:
            feed = await client.get(STREAM)
            snapshot = await read_event(feed)
            await asyncio.wait_for(draining.wait(), timeout=2)
            try:
                body = PARAMS | {"id": snapshot["id"]}
                assert (await client.post(REPLAY, json=body)).status == 409
            finally:
                release.set()
            error = await read_event(feed)
            assert error["kind"] == "error" and error["retryable"]

    asyncio.run(exercise())


def test_already_overdue_rest_snapshot_never_opens_replay_or_websocket(monkeypatch):
    bars = history("BTCUSDT", "1m", 300)
    bars[-1] = replace(bars[-1], received_ms=315_001)
    monkeypatch.setattr(server, "history", lambda *args: bars)
    monkeypatch.setattr(server, "updates", lambda *a, **kw: pytest.fail("stale history"))

    async def exercise():
        async with TestClient(TestServer(server.create_app())) as client:
            feed = await client.get(STREAM)
            error = await read_event(feed)
            assert error["kind"] == "error" and error["retryable"] and "id" not in error

    asyncio.run(exercise())


@pytest.mark.parametrize("status", [400, 401, 403, 404, 418, 429, 451, 503, None])
def test_api_errors_are_sanitized_and_retry_policy_is_explicit(monkeypatch, status):
    calls = []

    def fail(session, method, url, headers, **kwargs):
        assert method == "GET" and not headers.get("X-MBX-APIKEY")
        calls.append(url)
        if status is None:
            raise OSError("private-network-detail")
        return SimpleNamespace(
            status_code=status,
            headers={"Content-Type": "application/json"},
            json=lambda: {"code": -1000, "msg": "private-network-detail"},
        )

    monkeypatch.setattr(requests.Session, "request", fail)

    async def exercise():
        async with TestClient(TestServer(server.create_app())) as client:
            feed = await client.get(STREAM)
            error = await read_event(feed)
            assert error["kind"] == "error" and "private-network-detail" not in str(error)
            assert error["retryable"] is (status in (503, None))
            assert len(calls) == 1

    asyncio.run(exercise())


@pytest.mark.parametrize("status", [403, 429, 451, 503])
def test_ws_handshake_rejections_stop_retries_without_hiding_server_outages(monkeypatch, status):
    async def refuse(request):
        return web.Response(status=status, text="upstream-detail")

    async def exercise():
        app = web.Application()
        app.router.add_get("/stream", refuse)
        async with (
            TestServer(app) as exchange,
            TestClient(TestServer(server.create_app())) as client,
        ):
            url = str(exchange.make_url("/stream")).replace("http:", "ws:")
            monkeypatch.setattr(spot, "SPOT_WS_STREAMS_PROD_URL", url)
            monkeypatch.setattr(server, "history", history)
            feed = await client.get(STREAM)
            snapshot = await read_event(feed)
            error = await read_event(feed)
            assert error["kind"] == "error" and "upstream-detail" not in str(error)
            assert error["retryable"] is (status == 503)
            body = PARAMS | {"id": snapshot["id"]}
            assert (await client.post(REPLAY, json=body)).status == 409

    asyncio.run(exercise())
