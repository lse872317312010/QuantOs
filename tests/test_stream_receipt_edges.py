"""Check callback routing and local receipt precision with offline SDK messages."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from binance_sdk_spot.websocket_streams.models.book_ticker_response import BookTickerResponse
from binance_sdk_spot.websocket_streams.models.reference_price_response import (
    ReferencePriceResponse,
)

from bstocks_alpha import streaming
from bstocks_alpha.universe import BStockInstrument

SPY = BStockInstrument("SPYBUSDT", "SPYB", "USDT", "TRADING", 2)
OTHER = BStockInstrument("ABCBUSDT", "ABCB", "USDT", "TRADING", 3)


def book(symbol, key, bid="99", ask="101"):
    return BookTickerResponse.from_dict({"s": symbol, "u": key, "b": bid, "a": ask})


def reference(symbol, key):
    return ReferencePriceResponse.from_dict({"s": symbol, "t": key, "r": "100"})


def sample(state, ms, *products):
    at = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=ms)
    return state.observations(list(products) or [SPY], observed=at)


def counts(state, capsys):
    state.report_quality()
    (line,) = capsys.readouterr().out.splitlines()
    return json.loads(line.removeprefix("ws_quality="))


@pytest.mark.parametrize("ns", [1_001_000_000, 1_789_999_999_999_999_900])
def test_default_receipt_uses_the_actual_millisecond(monkeypatch, capsys, ns):
    # Float seconds round the first receipt down and the second up by one millisecond.
    clock = SimpleNamespace(time=lambda: ns / 1_000_000_000, time_ns=lambda: ns)
    monkeypatch.setattr(streaming, "time", clock)
    ms = ns // 1_000_000
    state = streaming.LiveBasisState()
    state.on_book(book(SPY.symbol, 42))
    state.on_reference(reference(SPY.symbol, ms + 1))
    state.on_reference(reference(SPY.symbol, ms))
    (row,) = sample(state, ms + 1)
    assert row.reference_timestamp_ms == ms
    assert row.book_age_ms == row.reference_receive_age_ms == 1
    assert counts(state, capsys)["reference"] == {"future_timestamp": 1, "accepted": 1}


def test_overflowing_midpoint_cannot_consume_a_higher_book_key(capsys):
    state = streaming.LiveBasisState()
    state.on_book(book(SPY.symbol, 42), 1000)
    state.on_reference(reference(SPY.symbol, 1000), 1000)
    state.on_book(book(SPY.symbol, 2**63 - 1, "1e308", "1e308"), 2000)
    before = sample(state, 2000)
    state.on_book(book(SPY.symbol, 43, "100"), 3000)
    (new,) = sample(state, 3000)
    assert (new.book_update_id, new.bid, new.book_age_ms) == (43, 100, 0)
    (old,) = before
    assert (old.book_update_id, old.bid, old.book_age_ms) == (42, 99, 1000)
    assert counts(state, capsys)["book"] == {"accepted": 2, "invalid_value": 1}


def test_large_representable_midpoint_remains_eligible():
    state = streaming.LiveBasisState()
    state.on_book(book(SPY.symbol, 42, "8e307", "8e307"), 1000)
    state.on_reference(
        ReferencePriceResponse.from_dict({"s": SPY.symbol, "t": 1000, "r": "8e307"}), 1000
    )
    (row,) = sample(state, 1000)
    assert row.mid == row.reference_price == 8e307


def test_wrong_subscription_cannot_update_either_symbols_quotes_or_clocks(capsys):
    state = streaming.LiveBasisState()
    state.on_book(book(OTHER.symbol, 99), 7000, expected_symbol=SPY.symbol)
    state.on_reference(reference(OTHER.symbol, 6900), 7000, expected_symbol=SPY.symbol)
    state.on_book(book(None, 99), 7000, expected_symbol=SPY.symbol)
    state.on_reference(reference("", 6900), 7000, expected_symbol=SPY.symbol)
    assert sample(state, 1000, SPY, OTHER) == []
    for product in (SPY, OTHER):
        expected = product.symbol.lower()
        state.on_book(book(product.symbol, 42), 2000, expected_symbol=expected)
        state.on_reference(reference(product.symbol, 1900), 2000, expected_symbol=expected)
    rows = sample(state, 2000, SPY, OTHER)
    assert [(r.symbol, r.book_update_id, r.reference_timestamp_ms) for r in rows] == [
        (SPY.symbol, 42, 1900),
        (OTHER.symbol, 42, 1900),
    ]
    report = counts(state, capsys)
    assert (
        report["book"]
        == report["reference"]
        == {
            "symbol_mismatch": 1,
            "missing_field": 1,
            "accepted": 2,
        }
    )
