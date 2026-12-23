import asyncio
import json
import traceback

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from bstocks_alpha import streaming
from bstocks_alpha.universe import BStockInstrument


@pytest.mark.parametrize("origin", [
    "http://localhost:0", "https://[::1]:", "http://localhost:65536",
    "http://localhost:private-test-port", "https://[private-test-host]",
    "http://[::1]private-test-host:80", "http://host name", "http://host\nname",
    "http://host?", "http://host#", "https://host\\path",
])
def test_proxy_format_errors_never_echo_input(monkeypatch, origin):
    monkeypatch.setenv("WSS_PROXY", origin)
    with pytest.raises(ValueError, match="without credentials") as failure:
        streaming._ws_proxy_from_env()
    assert "private-test" not in "".join(traceback.format_exception(failure.value))


@pytest.mark.parametrize(("origin", "host", "port"), [
    ("HTTPS://[2001:db8::1]:65535/", "[2001:db8::1]", 65535),
    ("http://localhost:0080", "localhost", 80),
])
def test_proxy_ports_and_ipv6_literals(monkeypatch, origin, host, port):
    monkeypatch.setenv("WSS_PROXY", origin)
    assert streaming._ws_proxy_from_env() == {
        "protocol": origin.split(":")[0].lower(), "host": host, "port": port,
    }


@pytest.mark.parametrize("scenario", [
    "confirmed", "rejected", "duplicate", "malformed", "list_error", "silent",
    "closed_after_book", "closed_during_list",
])
def test_sdk_requires_exact_server_subscriptions(scenario, monkeypatch, tmp_path, capsys):
    from binance_common import websocket

    if scenario == "silent":
        # Exercise the SDK's own timeout/cleanup path without the full 20 second wait.
        monkeypatch.setattr(websocket, "DEFAULT_WS_REQUEST_TIMEOUT_SECONDS", 0.25)
    instrument = BStockInstrument("SPYBUSDT", "SPYB", "USDT", "TRADING", 2)
    monkeypatch.setattr(streaming, "discover_bstocks", lambda **_: [instrument])
    output = tmp_path / "samples.csv"
    controls = []
    book, reference = "spybusdt@bookTicker", "spybusdt@referencePrice"

    async def serve(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        active = []
        async for message in ws:
            data = message.json()
            request_id = data.pop("id")
            controls.append(data)
            if data["method"] == "LIST_SUBSCRIPTIONS":
                if scenario == "closed_during_list":
                    await ws.close()
                elif scenario == "list_error":
                    await ws.send_json({"id": request_id, "error": {"msg": "private-test-detail"}})
                elif scenario != "silent":
                    result = {"duplicate": [book, book], "malformed": [book, {}]}.get(
                        scenario, active[::-1],
                    )
                    await ws.send_json({"id": request_id, "result": result})
                continue
            if scenario == "rejected" and reference in data["params"]:
                await ws.send_json({"id": request_id, "code": 2, "msg": "private-test-detail"})
                continue
            active.extend(data["params"])
            await ws.send_json({"id": request_id, "result": None})
            if scenario == "closed_after_book":
                await ws.close()
            elif scenario == "confirmed" and reference in active:
                # The route is subscribed but neither payload belongs to it.
                await ws.send_json({"stream": book, "data": {
                    "s": "OTHERUSDT", "u": 42, "b": "99", "B": "1", "a": "100", "A": "1",
                }})
                await ws.send_json({"stream": reference, "data": {
                    "s": "OTHERUSDT", "e": "referencePrice", "r": "101", "t": 1,
                }})
        return ws

    async def run():
        app = web.Application()
        app.router.add_get("/stream", serve)
        async with TestServer(app) as server:
            url = str(server.make_url("/stream")).replace("http:", "ws:")
            monkeypatch.setenv("STREAM_URL", url)
            call = streaming.collect_stream(
                csv_path=str(output), duration_seconds=0.05, sample_seconds=0.05,
                subscription_delay_seconds=30 if scenario == "closed_after_book" else 0.25,
            )
            async with asyncio.timeout(5):
                if scenario == "confirmed":
                    await call
                else:
                    reason = (
                        "closed during collection" if scenario.startswith("closed") else "subscription"
                    )
                    with pytest.raises(ConnectionError, match=reason) as failure:
                        await call
                    assert "private-test" not in str(failure.value)

    asyncio.run(run())
    expected = [{"method": "SUBSCRIBE", "params": [book]}]
    if scenario != "closed_after_book":
        expected.extend([
            {"method": "SUBSCRIBE", "params": [reference]}, {"method": "LIST_SUBSCRIPTIONS"},
        ])
    assert controls == expected
    lines = capsys.readouterr().out.splitlines()
    assert not output.exists()
    assert not any("private-test" in line for line in lines)
    assert sum(line.startswith("ws_event=cleanup_requested ") for line in lines) == 1
    failed = any(line.startswith("ws_event=subscription_failed ") for line in lines)
    assert failed == (scenario != "confirmed" and not scenario.startswith("closed"))
    if scenario == "confirmed":
        assert lines.count("subscribed instruments=1 streams=2") == 1
        quality, = [
            json.loads(line.split("=", 1)[1]) for line in lines if line.startswith("ws_quality=")
        ]
        assert quality["book"] == quality["reference"] == {"symbol_mismatch": 1}
    else:
        assert not any(line.startswith(("subscribed ", "sample=")) for line in lines)


def test_confirmed_pairs_stay_separate_and_stop_at_the_deadline(tmp_path, monkeypatch):
    """A long polling interval must not extend a short finite sampling window."""
    import csv
    import time

    instruments = [
        BStockInstrument(s, s.removesuffix("USDT"), "USDT", "TRADING", i)
        for i, s in enumerate(("SPYBUSDT", "ABCBUSDT"), start=1)
    ]
    monkeypatch.setattr(streaming, "discover_bstocks", lambda **_: instruments)
    output = tmp_path / "samples.csv"
    active = []

    async def serve(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            data = message.json()
            if data["method"] == "SUBSCRIBE":
                active.extend(data["params"])
                await ws.send_json({"id": data["id"], "result": None})
                continue
            # Both books first, then both references, before the final confirmation.
            for event in ("bookTicker", "referencePrice"):
                for i, item in enumerate(instruments, start=1):
                    if event == "bookTicker":
                        payload = {"u": i, "b": str(i * 10), "a": str(i * 10 + 2), "B": "1", "A": "1"}
                    else:
                        payload = {"e": event, "r": str(i * 10 + 1), "t": time.time_ns() // 1_000_000}
                    await ws.send_json({"stream": f"{item.symbol.lower()}@{event}",
                                        "data": {"s": item.symbol, **payload}})
            await ws.send_json({"id": data["id"], "result": active[::-1]})
        return ws

    async def run():
        app = web.Application()
        app.router.add_get("/stream", serve)
        async with TestServer(app) as server:
            monkeypatch.setenv("STREAM_URL", str(server.make_url("/stream")).replace("http:", "ws:"))
            async with asyncio.timeout(7):
                await streaming.collect_stream(
                    csv_path=str(output), symbols={i.symbol for i in instruments},
                    duration_seconds=0.1, sample_seconds=60, subscription_delay_seconds=0.25,
                )

    asyncio.run(run())
    with output.open(newline="", encoding="utf-8") as csv_file:
        rows = list(csv.DictReader(csv_file))
    assert [(r["symbol"], int(r["book_update_id"]), float(r["bid"]), float(r["reference_price"]))
            for r in rows] == [("SPYBUSDT", 1, 10.0, 11.0), ("ABCBUSDT", 2, 20.0, 21.0)]
