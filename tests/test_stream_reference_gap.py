"""An explicit null on the reference stream supersedes the old price, not its timestamp."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import TestServer
from binance_sdk_spot.websocket_streams.models.reference_price_response import (
    ReferencePriceResponse,
)

from bstocks_alpha import streaming
from bstocks_alpha.universe import BStockInstrument

SPY = BStockInstrument("SPYBUSDT", "SPYB", "USDT", "TRADING", 2)
OTHER = BStockInstrument("ABCBUSDT", "ABCB", "USDT", "TRADING", 3)


def reference(state, t, r, received, product=SPY, expected=None):
    fields = {"s": product.symbol, "e": "referencePrice", "t": t, "r": r}
    event = ReferencePriceResponse.model_validate_json(json.dumps(fields))
    state.on_reference(event, received, expected_symbol=expected)


def book(state, received, product=SPY):
    state.on_book(SimpleNamespace(s=product.symbol, b="99", a="101", u=received), received)


def sample(state, ms, *products):
    observed = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=ms)
    return state.observations(list(products) or [SPY], observed=observed)


def counts(state, capsys):
    state.report_quality()
    (line,) = capsys.readouterr().out.splitlines()
    return json.loads(line.removeprefix("ws_quality="))["reference"]


def test_unavailable_reference_blocks_new_books_until_a_strictly_newer_price(capsys):
    state = streaming.LiveBasisState()
    for product in (SPY, OTHER):
        book(state, 1000, product)
        reference(state, 900, "100", 1000, product)
    assert len(sample(state, 1000, SPY, OTHER)) == 2

    reference(state, 1200, None, 1210)
    book(state, 1220)
    (remaining,) = sample(state, 1220, SPY, OTHER)
    assert remaining.symbol == OTHER.symbol

    reference(state, 1100, "98", 1230)  # After 900 but predates the gap.
    reference(state, 1200, "98", 1240)
    reference(state, 1200, None, 1250)
    reference(state, 1300, None, 1310)
    reference(state, 1250, "98", 1320)
    assert not sample(state, 1320)
    reference(state, 1350, "100", 1360)
    (row,) = sample(state, 1370)
    assert (row.book_update_id, row.book_age_ms) == (1220, 150)
    assert (row.reference_price, row.reference_timestamp_ms) == (100, 1350)
    assert (row.reference_receive_age_ms, row.reference_lag_ms) == (10, 20)
    assert counts(state, capsys) == {
        "accepted": 3, "unavailable": 2, "out_of_order": 2, "conflict": 1, "duplicate": 1,
    }


def test_invalid_or_late_null_cannot_clear_a_current_price(capsys):
    state = streaming.LiveBasisState()
    book(state, 1000)
    reference(state, 950, "100", 1000)
    reference(state, 900, None, 1100)
    reference(state, 950, None, 1110)
    reference(state, 1121, None, 1120)
    reference(state, None, None, 1130)
    reference(state, 1100, None, 1120)  # Receipt went backwards.
    reference(state, 1200, None, 8000, expected=OTHER.symbol)
    (row,) = sample(state, 1200)
    assert (row.reference_price, row.reference_receive_age_ms) == (100, 200)
    assert counts(state, capsys) == {
        "accepted": 1, "out_of_order": 1, "conflict": 1, "future_timestamp": 1,
        "missing_field": 1, "clock_rollback": 1, "symbol_mismatch": 1,
    }


def test_initial_null_sets_a_lower_bound_on_the_first_price():
    state = streaming.LiveBasisState()
    book(state, 1000)
    reference(state, 950, None, 1000)
    reference(state, 940, "100", 1010)
    assert not sample(state, 1010)
    reference(state, 951, "101", 1020)
    (row,) = sample(state, 1020)
    assert row.reference_timestamp_ms == 951


def test_sdk_distinguishes_omitted_reference_from_explicit_null(monkeypatch, tmp_path, capsys):
    """Use the SDK's actual WebSocket decoder. Queue events before its ordered listing reply."""
    monkeypatch.setattr(streaming, "discover_bstocks", lambda **_: [SPY])
    path = tmp_path / "samples.csv"
    stream = "spybusdt@referencePrice"

    async def serve(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        active = []
        async for message in ws:
            data = message.json()
            if data["method"] == "LIST_SUBSCRIPTIONS":
                await ws.send_json({"stream": "spybusdt@bookTicker", "data": {
                    "s": SPY.symbol, "b": "99", "a": "101", "u": 1, "B": "1", "A": "1",
                }})
                for fields in ({"t": 1, "r": "100"}, {"t": 4}, {"t": 3, "r": None},
                               {"t": 2, "r": "98"}):
                    await ws.send_json({"stream": stream, "data": {
                        "s": SPY.symbol, "e": "referencePrice", **fields,
                    }})
                await ws.send_json({"id": data["id"], "result": active})
            else:
                active.extend(data["params"])
                await ws.send_json({"id": data["id"], "result": None})
        return ws

    async def run():
        app = web.Application()
        app.router.add_get("/stream", serve)
        async with TestServer(app, host="127.0.0.1") as server:
            monkeypatch.setenv("STREAM_URL", str(server.make_url("/stream").with_scheme("ws")))
            await asyncio.wait_for(streaming.collect_stream(
                csv_path=str(path), symbols={SPY.symbol}, duration_seconds=0.05,
            ), timeout=8)

    asyncio.run(run())
    assert not path.exists()
    lines = capsys.readouterr().out.splitlines()
    (report,) = [json.loads(s.split("=", 1)[1]) for s in lines if s.startswith("ws_quality=")]
    assert report["book"] == {"accepted": 1}
    assert report["reference"] == {
        "accepted": 1, "missing_field": 1, "unavailable": 1, "out_of_order": 1,
    }
