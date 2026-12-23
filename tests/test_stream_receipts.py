"""Use local SDK response models and injected receipt clocks. No network connection."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from binance_sdk_spot.websocket_streams.models.book_ticker_response import BookTickerResponse
from binance_sdk_spot.websocket_streams.models.reference_price_response import (
    ReferencePriceResponse,
)

from bstocks_alpha.streaming import LiveBasisState
from bstocks_alpha.universe import BStockInstrument

SPY = BStockInstrument("SPYBUSDT", "SPYB", "USDT", "TRADING", 2)
OTHER = BStockInstrument("ABCBUSDT", "ABCB", "USDT", "TRADING", 3)


def book(state, update, received, *, product=SPY, price="99"):
    data = {"s": product.symbol, "u": update, "b": price, "a": "101", "B": "1", "A": "1"}
    state.on_book(BookTickerResponse.model_validate_json(json.dumps(data)), received)


def reference(state, valid, received, *, product=SPY, price="100"):
    data = {"s": product.symbol, "t": valid, "r": price, "e": "referencePrice"}
    state.on_reference(ReferencePriceResponse.model_validate_json(json.dumps(data)), received)


def sample(state, millis, *products):
    at = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=millis)
    return state.observations(list(products) or [SPY], observed=at)


def counts(state, capsys):
    state.report_quality()
    (line,) = capsys.readouterr().out.splitlines()
    return json.loads(line.removeprefix("ws_quality="))


def test_unrepresentable_book_id_does_not_lock_out_the_next_update(capsys):
    state = LiveBasisState()
    book(state, 42, 1000)
    reference(state, 950, 1000)
    book(state, 2**63, 2000, price="79")
    state.on_book(SimpleNamespace(s=SPY.symbol, u=str(2**63), b="78", a="101"), 2500)
    (row,) = sample(state, 2500)
    assert (row.book_update_id, row.bid, row.book_age_ms) == (42, 99, 1500)
    book(state, 43, 3000, price="100")
    (row,) = sample(state, 3000)
    assert (row.book_update_id, row.bid) == (43, 100)
    book(state, 2**63 - 1, 4000, price="100")
    (row,) = sample(state, 4000)
    assert (row.book_update_id, row.book_age_ms) == (2**63 - 1, 0)
    assert counts(state, capsys)["book"] == {"accepted": 3, "invalid_value": 2}


def test_duplicates_bound_the_clock_without_refreshing_quotes_or_consuming_keys(capsys):
    state = LiveBasisState()
    book(state, 42, 1000)
    reference(state, 950, 1000)
    book(state, 42, 7000)
    reference(state, 950, 7000)
    before = counts(state, capsys)
    assert before["book"] == before["reference"] == {"accepted": 1, "duplicate": 1}

    book(state, 43, 2000, price="79")
    reference(state, 1990, 2000, price="80")
    assert sample(state, 2000) == []
    (stale,) = sample(state, 7000)
    assert (stale.bid, stale.reference_price) == (99, 100)
    assert (stale.book_age_ms, stale.reference_receive_age_ms) == (6000, 6000)
    # Reaching the last known receipt permits a newer key at unchanged prices.
    book(state, 43, 7000)
    reference(state, 1990, 7000)
    (recovered,) = sample(state, 7100)
    assert (recovered.book_age_ms, recovered.reference_receive_age_ms) == (100, 100)
    assert recovered.reference_lag_ms == 5110
    after = counts(state, capsys)
    assert after["book"] == after["reference"] == {"clock_rollback": 1, "accepted": 1}


def test_feed_and_symbol_clocks_are_independent_even_with_missing_values(capsys):
    state = LiveBasisState()
    for product in (SPY, OTHER):
        book(state, 42, 1000, product=product)
        reference(state, 950, 1000, product=product)
    book(state, 42, 9000)
    reference(state, 1500, 2000)
    book(state, 43, 2000, product=OTHER)
    reference(state, 1900, 2000, product=OTHER)
    (other,) = sample(state, 2000, SPY, OTHER)
    assert (other.symbol, other.book_update_id, other.reference_timestamp_ms) == (
        OTHER.symbol,
        43,
        1900,
    )
    reference(state, 99999, 3000)  # A future engine clock must not become a receipt.
    reference(state, None, 5000)
    reference(state, 3900, 4000)
    reference(state, 5900, 6000)
    book(state, None, 9500)
    book(state, 43, 9200)
    (row,) = sample(state, 9500)
    assert (row.book_update_id, row.book_age_ms) == (42, 8500)
    assert (row.reference_timestamp_ms, row.reference_receive_age_ms) == (5900, 3500)
    report = counts(state, capsys)
    assert report["reference"] == {
        "accepted": 5,
        "future_timestamp": 1,
        "missing_field": 1,
        "clock_rollback": 1,
    }
    assert report["book"] == {
        "accepted": 3,
        "duplicate": 1,
        "missing_update_id": 1,
        "clock_rollback": 1,
    }


@pytest.mark.parametrize("invalid", [True, -1, 1000.5, "2000", 2**63])
def test_invalid_receipt_neither_refreshes_nor_blocks_a_valid_callback(invalid, capsys):
    state = LiveBasisState()
    book(state, 42, invalid)
    reference(state, 950, invalid)
    assert sample(state, 1000) == []
    book(state, 42, 1000)
    reference(state, 950, 1000)
    (row,) = sample(state, 1000)
    assert (row.book_age_ms, row.reference_receive_age_ms) == (0, 0)
    report = counts(state, capsys)
    assert report["book"] == report["reference"] == {"invalid_value": 1, "accepted": 1}


def test_sampling_cannot_run_backwards_or_backdate_later_callbacks(capsys):
    state = LiveBasisState()
    book(state, 42, 1000)
    reference(state, 950, 1000)
    (row,) = sample(state, 7000)
    assert row.book_age_ms == 6000
    assert sample(state, 2000) == []
    book(state, 43, 3000)
    reference(state, 2950, 3000)
    assert sample(state, 7000) == [row]
    report = counts(state, capsys)
    assert report["book"] == report["reference"] == {"accepted": 1, "clock_rollback": 1}


def test_a_missing_feed_cannot_retroactively_fill_an_earlier_sample(capsys):
    state = LiveBasisState()
    book(state, 42, 1000)
    assert sample(state, 7000) == []
    reference(state, 1900, 2000)
    assert sample(state, 2000) == []
    assert sample(state, 7000) == []
    reference(state, 1900, 7000)
    (row,) = sample(state, 7000)
    assert (row.book_age_ms, row.reference_receive_age_ms, row.reference_lag_ms) == (6000, 0, 5100)
    assert counts(state, capsys)["reference"] == {"accepted": 1, "clock_rollback": 1}


def test_exact_millisecond_boundary_is_not_rounded_backwards():
    state = LiveBasisState()
    book(state, 1, 1001)
    reference(state, 1001, 1001)
    (row,) = sample(state, 1001)
    assert row.observed_timestamp_ms == 1001
    assert row.book_age_ms == row.reference_receive_age_ms == 0


@pytest.mark.parametrize(
    "start",
    [
        datetime(2026, 3, 8, 6, 59, 59, 999999, UTC),
        datetime(2026, 11, 1, 5, 59, 59, 999999, UTC),
        datetime(2026, 12, 31, 23, 59, 59, 999999, UTC),
    ],
)
def test_sampling_uses_exact_utc_across_clock_changes(start):
    eastern = ZoneInfo("America/New_York")
    state = LiveBasisState()
    millis = int(start.timestamp() * 1000)
    book(state, 42, millis)
    reference(state, millis, millis)
    assert state.observations([SPY], observed=start.astimezone(eastern))
    assert not state.observations([SPY], observed=start - timedelta(microseconds=1))
    later = start + timedelta(microseconds=1)
    (row,) = state.observations([SPY], observed=later.astimezone(eastern))
    assert row.observed_at_utc == later.isoformat()
    assert row.book_age_ms == row.reference_receive_age_ms == 1
