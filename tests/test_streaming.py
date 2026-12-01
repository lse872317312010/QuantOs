from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from bstocks_alpha.streaming import LiveBasisState, _select_instruments
from bstocks_alpha.universe import BStockInstrument


def instrument(symbol: str = "SPYBUSDT") -> BStockInstrument:
    return BStockInstrument(symbol, symbol.removesuffix("USDT"), "USDT", "TRADING", 2)


def test_live_state_pairs_book_and_reference_events() -> None:
    state = LiveBasisState()
    state.on_book(
        SimpleNamespace(s="SPYBUSDT", b="99.0", a="100.0", u=42),
        received_timestamp_ms=1_000,
    )
    state.on_reference(
        SimpleNamespace(s="SPYBUSDT", r="101.0", t=900),
        received_timestamp_ms=1_100,
    )

    observations = state.observations(
        [instrument()],
        observed=datetime.fromtimestamp(1.2, tz=UTC),
    )

    assert len(observations) == 1
    item = observations[0]
    assert item.book_update_id == 42
    assert item.book_age_ms == 200
    assert item.reference_receive_age_ms == 100
    assert item.reference_lag_ms == 300
    assert item.long_convergence_bps == pytest.approx(100.0)
    assert item.available_timestamp_ms == 1200
    assert state.observations([instrument()], observed=datetime.fromtimestamp(1.05, tz=UTC)) == []


def test_live_state_requires_both_event_types() -> None:
    state = LiveBasisState()
    state.on_book(
        SimpleNamespace(s="SPYBUSDT", b="99.0", a="100.0", u=42),
        received_timestamp_ms=1_000,
    )
    assert state.observations([instrument()]) == []


def test_select_instruments_rejects_unknown_symbol() -> None:
    instruments = [instrument()]
    with pytest.raises(ValueError, match="not discovered bStocks"):
        _select_instruments(instruments, {"NOTREALBUSDT"})


def test_flat_quotes_and_silent_streams_replay_with_distinct_freshness(tmp_path):
    from bstocks_alpha.data_plane import BOOK_SOURCE_ID, REFERENCE_SOURCE_ID, register_basis_csv
    from bstocks_alpha.dataset import append_snapshot_csv
    from quantos.data import (
        AnalyticalCatalog,
        DataQualityState,
        SnapshotBuilder,
        SnapshotSourceQuery,
    )

    state = LiveBasisState()
    source = tmp_path / "synthetic.csv"
    product = instrument()
    # Both prices stay flat. Silence starts after the second book and third reference.
    for second in (1, 6, 11, 16):
        millis = second * 1000
        if second <= 6:
            state.on_book(SimpleNamespace(s=product.symbol, b=99, a=100, u=second), millis)
        if second <= 11:
            state.on_reference(SimpleNamespace(s=product.symbol, r=100, t=millis), millis)
        batch = state.observations([product], observed=datetime.fromtimestamp(second, UTC))
        assert append_snapshot_csv(batch, source) == 1

    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    register_basis_csv(catalog, source, output_dir=tmp_path / "parquet")
    builder = SnapshotBuilder(catalog)
    sources = (
        SnapshotSourceQuery(BOOK_SOURCE_ID, "ts_event", "instrument_id", ("bid", "book_update_id")),
        SnapshotSourceQuery(REFERENCE_SOURCE_ID, "ts_event", "instrument_id", ("reference_price",)),
    )
    healthy, stale = DataQualityState.HEALTHY, DataQualityState.STALE
    for second, states in ((6, (healthy, healthy)), (11, (stale, healthy)), (16, (stale, stale))):
        snapshot = builder.build("SPYBUSDT.BINANCE", as_of=datetime.fromtimestamp(second, UTC),
                                 sources=sources)
        assert snapshot.values == {"bid": 99, "book_update_id": 6, "reference_price": 100}
        assert tuple(item.state for item in snapshot.quality) == states
