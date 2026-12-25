from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import pytest

from bstocks_alpha.data_plane import (
    BOOK_SOURCE_ID,
    REFERENCE_SOURCE_ID,
    register_basis_csv,
)
from quantos.data import (
    AnalyticalCatalog,
    DataQualityState,
    SnapshotBuilder,
    SnapshotSourceQuery,
    catalog_health,
)


def test_basis_csv_registers_two_sources_and_instruments(tmp_path: Path) -> None:
    csv_path = tmp_path / "basis.csv"
    csv_path.write_text(
        "observed_timestamp_ms,symbol,base_asset,inferred_underlying_ticker,bid,ask,mid,"
        "spread_bps,reference_price,reference_timestamp_ms,reference_lag_ms,"
        "external_calculation_id,book_age_ms,reference_receive_age_ms,book_update_id\n"
        "1791072000000,SPYBUSDT,SPY,SPY,100.0,100.2,100.1,19.98,100.15,"
        "1791071999900,100,123,20,30,77\n",
        encoding="utf-8",
    )
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")

    book_path, reference_path = register_basis_csv(
        catalog,
        csv_path,
        output_dir=tmp_path / "parquet",
    )

    assert book_path.exists()
    assert reference_path.exists()
    assert {source.source_id for source in catalog.list_sources()} == {
        BOOK_SOURCE_ID,
        REFERENCE_SOURCE_ID,
    }
    instruments = catalog.list_instruments()
    assert len(instruments) == 1
    assert instruments[0].instrument_id == "SPYBUSDT.BINANCE"
    assert instruments[0].underlying_id == "SPY"


def test_reference_arrivals_and_revisions_replay_only_when_known(tmp_path):
    start = datetime(2026, 11, 1, 5, 59, 59, tzinfo=UTC)
    event = int(start.timestamp() * 1000)
    source = tmp_path / "basis.csv"
    source.write_text(
        "observed_timestamp_ms,symbol,base_asset,inferred_underlying_ticker,bid,ask,mid,"
        "spread_bps,reference_price,reference_timestamp_ms,reference_lag_ms,"
        "external_calculation_id,book_age_ms,reference_receive_age_ms,book_update_id\n"
        f"{event + 1000},SPYBUSDT,SPY,SPY,10,12,11,1,11,{event},1000,1,50,0,3\n"
        f"{event + 2000},SPYBUSDT,SPY,SPY,10,12,11,1,12,{event},2000,1,50,0,4\n"
        f"{event + 3000},SPYBUSDT,SPY,SPY,10,12,11,1,13,{event},3000,1,50,0,5\n"
        f"{event + 3000},SPYBUSDT,SPY,SPY,10,12,11,1,14,{event},3000,1,50,0,6\n"
    )
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    register_basis_csv(catalog, source, output_dir=tmp_path / "parquet")
    spec = SnapshotSourceQuery(REFERENCE_SOURCE_ID, "ts_event", "instrument_id", ("reference_price",))
    builder = SnapshotBuilder(catalog)

    for delay, expected in ((999, None), (1000, 11), (1999, 11), (2000, 12), (3000, 14)):
        cutoff = start + timedelta(milliseconds=delay)
        snapshot = builder.build("SPYBUSDT.BINANCE", as_of=cutoff, sources=(spec,))
        assert snapshot.values.get("reference_price") == expected
        health = {report.source_id: report for report in catalog_health(catalog, as_of=cutoff)}
        assert (health[REFERENCE_SOURCE_ID].state is DataQualityState.UNAVAILABLE) == (expected is None)


def test_ambiguous_legacy_rest_capture_has_no_historical_availability(tmp_path):
    source = tmp_path / "rest.csv"
    source.write_text(
        "observed_timestamp_ms,symbol,base_asset,inferred_underlying_ticker,bid,ask,mid,"
        "spread_bps,reference_price,reference_timestamp_ms,reference_lag_ms,"
        "external_calculation_id,book_age_ms,reference_receive_age_ms,book_update_id\n"
        "1700000001000,X,X,X,10,12,11,1,10,1700000000000,1000,1,0,0,\n"
    )
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    register_basis_csv(catalog, source, output_dir=tmp_path / "parquet")
    reports = catalog_health(catalog, as_of=datetime(2026, 1, 1, tzinfo=UTC))
    assert all(report.state is DataQualityState.UNAVAILABLE for report in reports)


CAPTURE_MS = 1_791_072_000_000
CAPTURE_HEADER = (
    "observed_timestamp_ms,symbol,base_asset,inferred_underlying_ticker,bid,ask,mid,"
    "spread_bps,reference_price,reference_timestamp_ms,reference_lag_ms,"
    "external_calculation_id,book_age_ms,reference_receive_age_ms,book_update_id"
)


def write_capture(path, price, delay=0, header=CAPTURE_HEADER):
    timestamp = CAPTURE_MS + delay
    path.write_text(
        f"{header}\n"
        f"{timestamp},X,X,X,{price},{price + 2},{price + 1},1,{price + 1},"
        f"{timestamp},0,1,0,0,7\n"
    )


@pytest.mark.parametrize(("first", "other"), [
    ("1.0", "1"), ("True", "true"), ("1e3", "1000"), ("001", "1"), (" A ", "A"),
])
def test_symbol_text_survives_both_feeds_and_catalog_lookup(tmp_path, first, other):
    path = tmp_path / "capture.csv"
    symbols = (first, other, first)
    path.write_text(f"{CAPTURE_HEADER}\n" + "".join(
        f"{CAPTURE_MS + n},{symbol},X,X,10,12,11,1,11,{CAPTURE_MS + n},0,1,0,0,7\n"
        for n, symbol in enumerate(symbols)
    ))
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    paths = register_basis_csv(catalog, path, output_dir=tmp_path / "parquet")
    keys = {(i.instrument_id, i.symbol, i.raw_symbol) for i in catalog.list_instruments()}
    assert keys == {(s + ".BINANCE", s, s) for s in symbols}
    for source_id, parquet in zip((BOOK_SOURCE_ID, REFERENCE_SOURCE_ID), paths, strict=True):
        assert duckdb.execute(
            "SELECT instrument_id FROM read_parquet(?) ORDER BY capture_sequence", [str(parquet)],
        ).fetchall() == [(s + ".BINANCE",) for s in symbols]
        # The middle row belongs to the other instrument, even under type inference.
        assert catalog.query_as_of(
            source_id, as_of=datetime.fromtimestamp((CAPTURE_MS + 1) / 1000, UTC),
            timestamp_column="ts_event", instrument_column="instrument_id",
            instrument_id=first + ".BINANCE", columns=("capture_sequence",),
        ) == [{"capture_sequence": 1}]


@pytest.mark.parametrize("bad", ["", '""', "  ", "\t\u2003"])
def test_invalid_symbol_cannot_publish_or_replace_a_pair(tmp_path, bad):
    path, output = tmp_path / "capture.csv", tmp_path / "parquet"
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    write_capture(path, 10)
    before = register_basis_csv(catalog, path, output_dir=output)
    sources, instruments = catalog.registered_sources(), catalog.list_instruments()
    path.write_text(
        f"{CAPTURE_HEADER}\n"
        f"{CAPTURE_MS},Y,Y,Y,20,22,21,1,21,{CAPTURE_MS},0,1,0,0,7\n"
        f"{CAPTURE_MS},{bad},Z,Z,30,32,31,1,31,{CAPTURE_MS},0,1,0,0,8\n"
    )
    with pytest.raises(ValueError, match="symbol"):
        register_basis_csv(catalog, path, output_dir=output)
    reopened = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    assert reopened.registered_sources() == sources
    assert reopened.list_instruments() == instruments
    assert set(output.iterdir()) == set(before)


def test_missing_symbol_column_cannot_publish_a_pair(tmp_path):
    path, output = tmp_path / "capture.csv", tmp_path / "parquet"
    write_capture(path, 10, header=CAPTURE_HEADER.replace(",symbol,", ",ticker,"))
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    with pytest.raises(ValueError, match="symbol"):
        register_basis_csv(catalog, path, output_dir=output)
    assert not list(output.glob("*.parquet"))
    assert not catalog.list_instruments() and not catalog.list_sources()


@pytest.mark.parametrize("field", [
    "capture_sequence", "ts_observed_ms", "known_ms", "ts_capture",
    "instrument_id", "ts_book", "ts_reference", "ts_available",
    "INSTRUMENT_ID", "Known_MS", "TS_AVAILABLE",
])
def test_csv_cannot_supply_derived_columns(tmp_path, field):
    path, output = tmp_path / "capture.csv", tmp_path / "parquet"
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    row = f"{CAPTURE_MS},X,X,X,10,12,11,1,11,{CAPTURE_MS},0,1,0,0,7"
    value = {
        "capture_sequence": "91",
        "known_ms": str(CAPTURE_MS),
        "instrument_id": "OTHER.BINANCE",
    }.get(field.lower(), "2026-10-03T23:59:55Z")
    path.write_text(f"{CAPTURE_HEADER},{field}\n{row},{value}\n")
    with pytest.raises(ValueError, match=field):
        register_basis_csv(catalog, path, output_dir=output)
    assert not list(output.glob("*.parquet"))
    assert not catalog.list_instruments() and not catalog.list_sources()


def test_shadowed_clock_cannot_publish_a_delayed_pair_early(tmp_path):
    path, output = tmp_path / "capture.csv", tmp_path / "parquet"
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    header = f"{CAPTURE_HEADER},available_timestamp_ms,ts_available_note"
    row = f"{CAPTURE_MS},X,X,X,10,12,11,1,11,{CAPTURE_MS},0,1,0,0,7,{CAPTURE_MS + 30_000},note"
    path.write_text(f"{header}\n{row}\n")
    before = register_basis_csv(catalog, path, output_dir=output)
    sources = catalog.registered_sources()
    path.write_text(f"{header},KNOWN_MS\n{row},{CAPTURE_MS}\n")
    with pytest.raises(ValueError, match="KNOWN_MS"):
        register_basis_csv(catalog, path, output_dir=output)

    reopened = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    assert reopened.registered_sources() == sources
    assert set(output.iterdir()) == set(before)
    available = datetime.fromtimestamp(CAPTURE_MS / 1000, UTC) + timedelta(seconds=30)
    for source in (BOOK_SOURCE_ID, REFERENCE_SOURCE_ID):
        for cutoff in (available - timedelta(microseconds=1), available):
            rows = reopened.query_as_of(
                source, as_of=cutoff, timestamp_column="ts_event", columns=("ts_available",),
            )
            assert rows == ([] if cutoff < available else [{"ts_available": available}])


@pytest.mark.parametrize(("capture_time", "available_delay_ms", "update_id", "expected"), [
    ("2026-11-30T06:46:08.774783+00:00", 0, "", 783),
    ("2026-11-30T06:46:08.774783000Z", 0, "", 783),
    ("  2026-11-30 12:31:08.774783000+05:45  ", 0, "", 783),
    ("2026-11-29T23:16:08.774783-07:30", None, "7", 783),
    ("2026-11-30T06:46:08.7747839Z", 0, "", None),
    ("2026-11-30T14:46:08.7747830000001+08:00", None, "7", None),
    ("2026-11-30T01:46:08.774000001-05:00", 1, "7", None),
    ("2026-11-30T14:46:08.774783+08:00", 0, "", 783),
    ("2026-11-30T06:46:08.774783Z", 1, "", 1000),
    ("2026-11-30T06:46:08.774783Z", None, "7", 783),
    ("2026-11-30T06:46:08.774783Z", None, "", None),
    ("", 0, "", 0),
    ("   ", None, "7", 0),
    ("   ", None, "", None),
    ("\u00a0", None, "7", None),
    ("2026-11-30T06:46:08.774783", 0, "", None),
    ("2026-11-30T06:46:08.775783Z", 0, "", None),
    ("invalid", 0, "", None),
])
def test_capture_availability_preserves_precise_clock(
    tmp_path, capture_time, available_delay_ms, update_id, expected,
):
    # The exact receipt is later than its legacy millisecond representation.
    observed = datetime(2026, 11, 30, 6, 46, 8, 774000, UTC)
    observed_ms = 1_796_021_168_774
    available_ms = "" if available_delay_ms is None else observed_ms + available_delay_ms
    source = tmp_path / "capture.csv"
    source.write_text(
        f"{CAPTURE_HEADER},observed_at_utc,available_timestamp_ms\n"
        f"{observed_ms},X,X,X,10,12,11,1,11,{observed_ms},0,1,0,0,{update_id},"
        f"{capture_time},{available_ms}\n",
        encoding="utf-8",
    )
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    register_basis_csv(catalog, source, output_dir=tmp_path / "parquet")
    sources = (
        SnapshotSourceQuery(BOOK_SOURCE_ID, "ts_event", "instrument_id", ("bid",)),
        SnapshotSourceQuery(REFERENCE_SOURCE_ID, "ts_event", "instrument_id", ("reference_price",)),
    )
    builder = SnapshotBuilder(catalog)
    cutoff = observed + timedelta(microseconds=expected if expected is not None else 2000)
    source_ids = (BOOK_SOURCE_ID, REFERENCE_SOURCE_ID)
    early = cutoff - timedelta(microseconds=1)

    assert builder.build("X.BINANCE", as_of=early, sources=sources).values == {}
    snapshot = builder.build("X.BINANCE", as_of=cutoff, sources=sources)
    health = {report.source_id: report.state for report in catalog_health(catalog, as_of=cutoff)}
    if expected is None:
        assert snapshot.values == {}
        assert health == dict.fromkeys(source_ids, DataQualityState.UNAVAILABLE)
    else:
        assert snapshot.values == {"bid": 10, "reference_price": 11}
        assert health == dict.fromkeys(source_ids, DataQualityState.HEALTHY)
        for source_id in source_ids:
            rows = catalog.query_as_of(
                source_id, as_of=cutoff, timestamp_column="ts_event", columns=("ts_available",),
            )
            assert rows == [{"ts_available": cutoff}]


def test_normalized_invalid_iso_clocks_cannot_replace_a_verified_pair(tmp_path):
    # DuckDB can normalize invalid offsets and 24:00 to this exact UTC instant.
    at = datetime(2026, 1, 2, tzinfo=UTC)
    ms = int(at.timestamp() * 1000)
    bad = (
        "2026-01-02T01:00:00+00:60",
        "2025-12-31T23:00:00-25:00",
        "2026-01-03T00:00:00+24:00",
        "2026-01-01T24:00:00Z",
        "2026-01-01T23:59:60Z",
        "2026/01/02 00:00:00Z",
        "2026-1-2T00:00:00Z",
        "2026-01-02T0:0:0Z",
        "2026-01-02  00:00:00Z",
        "2026-01-02T00:00:00.+00:00",
        "2026-01-02T00:00Z",
        "2026-01-02Z",
        "\t2026-01-02T00:00:00Z",
    )
    source = tmp_path / "capture.csv"
    row = f"{ms},X,X,X,10,12,11,1,11,{ms},0,1,0,0,7,"
    source.write_text(
        f"{CAPTURE_HEADER},observed_at_utc,available_timestamp_ms\n"
        f"{row}2026-01-02T00:00:00Z,{ms}\n"
        + "".join(f"{row}{text},{ms + 1}\n" for text in bad)
    )
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    paths = register_basis_csv(catalog, source, output_dir=tmp_path / "parquet")
    for path in paths:
        assert duckdb.execute(
            "SELECT ts_available FROM read_parquet(?) ORDER BY capture_sequence", [str(path)],
        ).fetchall() == [(at,)] + [(None,)] * len(bad)
    for source_id in (BOOK_SOURCE_ID, REFERENCE_SOURCE_ID):
        assert catalog.query_as_of(
            source_id, as_of=at + timedelta(seconds=1), timestamp_column="ts_event",
            columns=("capture_sequence",), limit=len(bad) + 1,
        ) == [{"capture_sequence": 1}]


def test_unrepresentable_capture_stays_archived_without_shadowing_prior_pair(tmp_path):
    path = tmp_path / "capture.csv"
    row = "1796021168774,X,X,X,10,12,11,1,11,1796021168774,0,1,0,0,7,"
    path.write_text(
        f"{CAPTURE_HEADER},observed_at_utc\n"
        f"{row}2026-11-30T06:46:08.774783000Z\n"
        f"{row}2026-11-30T06:46:08.774783001Z\n"
    )
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    paths = register_basis_csv(catalog, path, output_dir=tmp_path / "parquet")
    cutoff = datetime(2026, 11, 30, 6, 46, 8, 774783, UTC)
    for parquet in paths:
        assert duckdb.execute(
            "SELECT capture_sequence, ts_available FROM read_parquet(?) ORDER BY capture_sequence",
            [str(parquet)],
        ).fetchall() == [(1, cutoff), (2, None)]
    for source_id in (BOOK_SOURCE_ID, REFERENCE_SOURCE_ID):
        assert catalog.query_as_of(
            source_id, as_of=cutoff, timestamp_column="ts_event", columns=("capture_sequence",),
        ) == [{"capture_sequence": 1}]


@pytest.mark.parametrize("column", ["book_age_ms", "reference_receive_age_ms"])
@pytest.mark.parametrize("bad_age", ["-1", "", "NaN", "inf", "2.5", "1.00000000000000001"])
def test_invalid_receipt_age_blocks_replacement_of_both_sources(tmp_path, column, bad_age):
    path = tmp_path / "capture.csv"
    output = tmp_path / "parquet"
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    write_capture(path, 10)
    before = register_basis_csv(catalog, path, output_dir=output)
    original = path.read_text()
    write_capture(path, 20, delay=1000)
    row = path.read_text().splitlines()[1].split(",")
    row[CAPTURE_HEADER.split(",").index(column)] = bad_age
    path.write_text(original + ",".join(row) + "\n")

    # A bad final row must neither look healthy nor publish a truncated first row.
    with pytest.raises(duckdb.InvalidInputException, match=column):
        register_basis_csv(catalog, path, output_dir=output)

    reopened = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    assert set(output.glob("*.parquet")) == set(before)
    assert [reopened.source_parquet_path(s) for s in (BOOK_SOURCE_ID, REFERENCE_SOURCE_ID)] == [
        str(p) for p in before
    ]


@pytest.mark.parametrize("invalid", ["not-an-age", "9223372036854775808"])
def test_invalid_first_capture_publishes_nothing(tmp_path, invalid):
    source = tmp_path / "capture.csv"
    source.write_text(
        f"{CAPTURE_HEADER}\n"
        f"{CAPTURE_MS},X,X,X,10,12,11,1,11,{CAPTURE_MS},0,1,0,{invalid},7\n"
    )
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    with pytest.raises(duckdb.InvalidInputException, match="reference_receive_age_ms"):
        register_basis_csv(catalog, source, output_dir=tmp_path / "parquet")
    assert not list(catalog.list_sources())
    assert not list(catalog.list_instruments())
    assert not list((tmp_path / "parquet").glob("*.parquet"))


def test_whole_receipt_ages_are_preserved_separately_from_reference_lag(tmp_path):
    source = tmp_path / "capture.csv"
    source.write_text(
        f"{CAPTURE_HEADER}\n"
        f"{CAPTURE_MS},X,X,X,10,12,11,1,11,{CAPTURE_MS - 800},800,1,5000,15.0,7\n"
    )
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    register_basis_csv(catalog, source, output_dir=tmp_path / "parquet")
    cutoff = datetime.fromtimestamp(CAPTURE_MS / 1000, UTC)
    specs = (
        SnapshotSourceQuery(BOOK_SOURCE_ID, "ts_event", "instrument_id", ("book_age_ms",)),
        SnapshotSourceQuery(
            REFERENCE_SOURCE_ID, "ts_event", "instrument_id",
            ("reference_receive_age_ms", "reference_lag_ms"),
        ),
    )
    snap = SnapshotBuilder(catalog).build("X.BINANCE", as_of=cutoff, sources=specs)
    assert snap.values == {
        "book_age_ms": 5000, "reference_receive_age_ms": 15, "reference_lag_ms": 800,
    }
    assert [report.state for report in snap.quality] == [
        DataQualityState.STALE, DataQualityState.HEALTHY,
    ]
    assert [report.freshness_s for report in snap.quality] == [5.0, 0.8]


def test_failed_second_export_preserves_both_previous_files(tmp_path):
    path = tmp_path / "capture.csv"
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    output = tmp_path / "parquet"
    write_capture(path, 10)
    previous = register_basis_csv(catalog, path, output_dir=output)
    before = [p.read_bytes() for p in previous]
    write_capture(path, 20, header=CAPTURE_HEADER.replace("reference_price,", "missing_price,"))
    with pytest.raises(duckdb.BinderException):
        register_basis_csv(catalog, path, output_dir=output)
    assert [p.read_bytes() for p in previous] == before
    assert [catalog.source_parquet_path(s) for s in (BOOK_SOURCE_ID, REFERENCE_SOURCE_ID)] == [
        str(p) for p in previous
    ]


def test_registry_failure_rolls_back_and_retry_reuses_verified_files(tmp_path, monkeypatch):
    path = tmp_path / "capture.csv"
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    output = tmp_path / "parquet"
    write_capture(path, 10)
    previous = register_basis_csv(catalog, path, output_dir=output)
    before = [p.read_bytes() for p in previous]
    write_capture(path, 30, delay=1000)
    register = catalog.register_source

    def fail_second(source, **kwargs):
        if source.source_id == REFERENCE_SOURCE_ID:
            raise RuntimeError("injected registry failure")
        register(source, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(catalog, "register_source", fail_second)
        with pytest.raises(RuntimeError, match="injected"):
            register_basis_csv(catalog, path, output_dir=output)
    reopened = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    assert [reopened.source_parquet_path(s) for s in (BOOK_SOURCE_ID, REFERENCE_SOURCE_ID)] == [
        str(p) for p in previous
    ]
    current = register_basis_csv(reopened, path, output_dir=output)
    assert current != previous
    assert register_basis_csv(reopened, path, output_dir=output) == current
    assert [p.read_bytes() for p in previous] == before


@pytest.mark.parametrize("report", ["snapshot", "health"])
def test_import_during_multi_source_read_is_visible_only_on_next_report(tmp_path, monkeypatch, report):
    path = tmp_path / "capture.csv"
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    output = tmp_path / "parquet"
    write_capture(path, 10)
    register_basis_csv(catalog, path, output_dir=output)
    write_capture(path, 20, delay=1000)
    query = catalog.query_as_of
    calls = 0

    def interleaved_query(*args, **kwargs):
        nonlocal calls
        rows = query(*args, **kwargs)
        calls += 1
        if calls == 1:
            register_basis_csv(catalog, path, output_dir=output)
        return rows

    monkeypatch.setattr(catalog, "query_as_of", interleaved_query)
    cutoff = datetime.fromtimestamp(CAPTURE_MS / 1000 + 3, UTC)
    if report == "snapshot":
        specs = (
            SnapshotSourceQuery(BOOK_SOURCE_ID, "ts_event", "instrument_id", ("bid",)),
            SnapshotSourceQuery(REFERENCE_SOURCE_ID, "ts_event", "instrument_id", ("reference_price",)),
        )
        builder = SnapshotBuilder(catalog)
        first = builder.build("X.BINANCE", as_of=cutoff, sources=specs)
        second = builder.build("X.BINANCE", as_of=cutoff, sources=specs)
        assert first.values == {"bid": 10, "reference_price": 11}
        assert second.values == {"bid": 20, "reference_price": 21}
    else:
        assert [row.freshness_s for row in catalog_health(catalog, as_of=cutoff)] == [3, 3]
        assert [row.freshness_s for row in catalog_health(catalog, as_of=cutoff)] == [2, 2]


@pytest.mark.parametrize("side", [0, 1], ids=["book", "reference"])
@pytest.mark.parametrize("damage", ["wrong-pair", "truncated"])
def test_retry_rejects_mismatched_parquet_and_keeps_active_pair(tmp_path, side, damage):
    path = tmp_path / "capture.csv"
    output = tmp_path / "parquet"
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    write_capture(path, 10)
    first = register_basis_csv(catalog, path, output_dir=output)
    write_capture(path, 30)
    active = register_basis_csv(catalog, path, output_dir=output)

    # A different, readable file can carry the same clocks and pass freshness checks.
    wrong = active[side].read_bytes()
    first[side].write_bytes(wrong if damage == "wrong-pair" else wrong[:-8])
    before = {p: p.read_bytes() for p in output.iterdir()}
    write_capture(path, 10)
    with pytest.raises(ValueError, match="SHA-256"):
        register_basis_csv(catalog, path, output_dir=output)

    reopened = AnalyticalCatalog(catalog.path)
    assert [reopened.source_parquet_path(s) for s in (BOOK_SOURCE_ID, REFERENCE_SOURCE_ID)] == [
        str(p.resolve()) for p in active
    ]
    assert {p: p.read_bytes() for p in output.iterdir()} == before

    def read_pair():
        return SnapshotBuilder(reopened).build(
            "X.BINANCE",
            as_of=datetime.fromtimestamp(CAPTURE_MS / 1000, UTC),
            sources=(
                SnapshotSourceQuery(BOOK_SOURCE_ID, "ts_event", "instrument_id", ("bid",)),
                SnapshotSourceQuery(
                    REFERENCE_SOURCE_ID, "ts_event", "instrument_id", ("reference_price",)
                ),
            ),
        ).values

    assert read_pair() == {"bid": 30, "reference_price": 31}
    # Recover in a fresh directory, leaving conflicting bytes available for inspection.
    rebuilt = register_basis_csv(reopened, path, output_dir=tmp_path / "recovered")
    assert [p.name for p in rebuilt] == [p.name for p in first]
    assert read_pair() == {"bid": 10, "reference_price": 11}
    assert {p: p.read_bytes() for p in output.iterdir()} == before


@pytest.mark.parametrize("arrival", ["identical", "conflict", "link-failure"])
def test_publication_never_replaces_a_competing_reference(tmp_path, monkeypatch, arrival):
    path = tmp_path / "capture.csv"
    write_capture(path, 10)
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    output = tmp_path / "parquet"
    link = Path.hardlink_to
    competing = tmp_path / "competing.parquet"

    def race(destination, staged):
        if staged.name == "reference.parquet":
            if arrival == "link-failure":
                raise PermissionError("hard links disabled")
            competing.write_bytes(staged.read_bytes() if arrival == "identical" else b"other")
            link(destination, competing)
        link(destination, staged)

    monkeypatch.setattr(Path, "hardlink_to", race)
    if arrival == "identical":
        _, reference = register_basis_csv(catalog, path, output_dir=output)
        assert reference.samefile(competing)
        assert catalog.source_parquet_path(REFERENCE_SOURCE_ID) == str(reference.resolve())
    else:
        error = PermissionError if arrival == "link-failure" else ValueError
        with pytest.raises(error):
            register_basis_csv(catalog, path, output_dir=output)
        assert not catalog.list_sources()
        assert not catalog.list_instruments()
        if arrival == "conflict":
            reference, = output.glob("reference-*.parquet")
            assert reference.samefile(competing)
            assert reference.read_bytes() == b"other"


def test_same_bytes_through_symlink_are_not_a_stable_artifact(tmp_path):
    path = tmp_path / "capture.csv"
    write_capture(path, 10)
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    book, _ = register_basis_csv(catalog, path, output_dir=tmp_path / "original")
    output = tmp_path / "retry"
    output.mkdir()
    alias = output / book.name
    try:
        alias.symlink_to(book)
    except (NotImplementedError, PermissionError):
        pytest.skip("symlink creation unavailable")
    with pytest.raises(ValueError, match="regular Parquet file"):
        register_basis_csv(catalog, path, output_dir=output)
    assert alias.is_symlink()
    assert catalog.source_parquet_path(BOOK_SOURCE_ID) == str(book.resolve())


@pytest.mark.parametrize("side", [0, 1], ids=["book", "reference"])
def test_registered_parquet_replacement_is_isolated_at_read_time(tmp_path, side):
    from quantos.data.catalog import SourceAvailabilityError
    from quantos.evidence import DataQualityEvidenceProvider
    from quantos.risk import DataQualityRiskProvider

    path = tmp_path / "capture.csv"
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    write_capture(path, 30)
    donor = register_basis_csv(catalog, path, output_dir=tmp_path / "other")
    write_capture(path, 10)
    active = register_basis_csv(catalog, path, output_dir=tmp_path / "active")
    ids = (BOOK_SOURCE_ID, REFERENCE_SOURCE_ID)
    fields = ("bid", "reference_price")
    cutoff = datetime.fromtimestamp(CAPTURE_MS / 1000, UTC)
    sources = tuple(
        SnapshotSourceQuery(source, "ts_event", "instrument_id", (field,))
        for source, field in zip(ids, fields, strict=True)
    )
    builder = SnapshotBuilder(AnalyticalCatalog(catalog.path))

    def snapshot():
        return builder.build("X.BINANCE", as_of=cutoff, sources=sources)

    expected = {"bid": 10, "reference_price": 11}
    assert snapshot().values == expected
    # Same schema and timestamps, valid Parquet, different prices. No re-import.
    active[side].write_bytes(donor[side].read_bytes())
    damaged = snapshot()
    assert damaged.values == {fields[1 - side]: expected[fields[1 - side]]}
    assert damaged.source_ids == (ids[1 - side],)
    assert damaged.quality[side].state is DataQualityState.UNAVAILABLE
    assert damaged.quality[1 - side].state is DataQualityState.HEALTHY
    reports = {q.source_id: q for q in catalog_health(catalog, as_of=cutoff)}
    assert reports[ids[side]].state is DataQualityState.UNAVAILABLE
    assert reports[ids[1 - side]].state is DataQualityState.HEALTHY
    assert str(tmp_path) not in reports[ids[side]].issues[0]
    with pytest.raises(SourceAvailabilityError, match="SHA-256"):
        catalog.query_as_of(ids[side], as_of=cutoff, timestamp_column="ts_event")
    context = {"snapshot": damaged}
    evidence = DataQualityEvidenceProvider().collect_evidence(
        instrument="X.BINANCE", as_of=cutoff, context=context,
    )
    assert DataQualityRiskProvider().assess(
        instrument="X.BINANCE", as_of=cutoff, evidence=evidence, context=context,
    ).blockers
    register_basis_csv(catalog, path, output_dir=tmp_path / "recovered")
    assert snapshot().values == expected
    assert active[side].read_bytes() == donor[side].read_bytes()


def test_glob_directory_cannot_redirect_verified_reads_or_replace_pair(tmp_path):
    from quantos.data.catalog import SourceAvailabilityError

    path = tmp_path / "capture.csv"
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    write_capture(path, 10)
    active = register_basis_csv(catalog, path, output_dir=tmp_path / "original")
    write_capture(path, 30)
    with pytest.raises(SourceAvailabilityError, match="literal absolute"):
        register_basis_csv(catalog, path, output_dir=tmp_path / "batch[1]")
    ids = (BOOK_SOURCE_ID, REFERENCE_SOURCE_ID)
    assert [catalog.source_parquet_path(i) for i in ids] == [str(p.resolve()) for p in active]


@pytest.mark.parametrize("fault", ["missing", "symlink", "replaced-during-query"])
def test_read_checks_pinned_file_identity(tmp_path, monkeypatch, fault):
    from contextlib import contextmanager

    from quantos.data.catalog import SourceAvailabilityError

    path = tmp_path / "capture.csv"
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    write_capture(path, 10)
    book, _ = register_basis_csv(catalog, path, output_dir=tmp_path / "active")
    replacement = tmp_path / "replacement.parquet"
    replacement.write_bytes(book.read_bytes())
    if fault == "replaced-during-query":
        connection = catalog.connection

        @contextmanager
        def swap_after_query(*args, **kwargs):
            with connection(*args, **kwargs) as db:
                yield db
            replacement.replace(book)

        # Resolve the registration before interleaving with the data query.
        monkeypatch.setattr(catalog, "connection", swap_after_query)
    else:
        book.unlink()
        if fault == "symlink":
            try:
                book.symlink_to(replacement)
            except (NotImplementedError, PermissionError):
                pytest.skip("symlink creation unavailable")
    registered = AnalyticalCatalog(catalog.path).registered_sources()[BOOK_SOURCE_ID]
    with pytest.raises(SourceAvailabilityError, match="Parquet") as exc:
        catalog.query_as_of(
            BOOK_SOURCE_ID, timestamp_column="ts_event",
            as_of=datetime.fromtimestamp(CAPTURE_MS / 1000, UTC), registration=registered,
        )
    assert str(tmp_path) not in str(exc.value)


def test_literal_capture_cannot_select_a_different_csv_by_glob(tmp_path):
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    output = tmp_path / "output"
    original = tmp_path / "original.csv"
    write_capture(original, 20)
    previous = register_basis_csv(catalog, original, output_dir=output)
    before = catalog.registered_sources()
    # Both are real files. DuckDB interprets the brackets as a character class.
    requested = tmp_path / "input[1].csv"
    write_capture(requested, 10)
    write_capture(tmp_path / "input1.csv", 30)
    with pytest.raises(ValueError, match="literal CSV"):
        register_basis_csv(catalog, requested, output_dir=output)
    assert catalog.registered_sources() == before
    assert set(output.iterdir()) == set(previous)


def test_capture_digest_tracks_exact_input_even_when_quotes_are_unchanged(tmp_path):
    from hashlib import sha256

    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    path = tmp_path / "capture.csv"
    write_capture(path, 10)
    canonical = path.read_bytes().replace(b"\r\n", b"\n")
    for raw in (canonical, canonical.replace(b"\n", b"\r\n")):
        path.write_bytes(raw)
        files = register_basis_csv(catalog, path, output_dir=tmp_path / "output")
        sources = AnalyticalCatalog(catalog.path).registered_sources()
        for key, parquet in zip((BOOK_SOURCE_ID, REFERENCE_SOURCE_ID), files, strict=True):
            metadata = sources[key].source.metadata
            assert metadata["capture_sha256"] == sha256(raw).hexdigest()
            assert metadata["parquet_sha256"] == sha256(parquet.read_bytes()).hexdigest()
            assert str(path) not in str(metadata)


@pytest.mark.parametrize("mutation", ["append", "replace"])
def test_capture_change_before_materialization_preserves_previous_pair(
    tmp_path, monkeypatch, mutation,
):
    from bstocks_alpha import data_plane

    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    path = tmp_path / "capture.csv"
    output = tmp_path / "output"
    write_capture(path, 10)
    previous = register_basis_csv(catalog, path, output_dir=output)
    before = catalog.registered_sources()
    write_capture(path, 20)
    replacement = tmp_path / "replacement.csv"
    write_capture(replacement, 30)
    digest = data_plane._sha256

    def change_after_hash(file):
        result = digest(file)
        if file == path:
            if mutation == "append":
                with file.open("ab") as stream:
                    stream.write(replacement.read_bytes().splitlines(keepends=True)[1])
            else:
                replacement.replace(file)
        return result

    monkeypatch.setattr(data_plane, "_sha256", change_after_hash)
    with pytest.raises(ValueError, match="capture changed"):
        register_basis_csv(catalog, path, output_dir=output)
    assert catalog.registered_sources() == before
    assert set(output.iterdir()) == set(previous)


@pytest.mark.parametrize(
    "column", ["observed_timestamp_ms", "reference_timestamp_ms", "available_timestamp_ms"]
)
@pytest.mark.parametrize("suffix", [".4", ".0000000000001"])
def test_fractional_clock_cannot_replace_registered_pair(tmp_path, column, suffix):
    source = tmp_path / "capture.csv"
    output = tmp_path / "parquet"
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    write_capture(source, 10)
    previous = register_basis_csv(catalog, source, output_dir=output)
    registrations = catalog.registered_sources()

    header = CAPTURE_HEADER + ",available_timestamp_ms"
    good = f"{CAPTURE_MS},X,X,X,20,22,21,1,21,{CAPTURE_MS},0,1,0,0,7,{CAPTURE_MS}"
    bad = good.split(",")
    bad[header.split(",").index(column)] += suffix
    source.write_text(f"{header}\n{good}\n{','.join(bad)}\n")
    with pytest.raises(duckdb.InvalidInputException, match=column):
        register_basis_csv(catalog, source, output_dir=output)

    assert catalog.registered_sources() == registrations
    assert set(output.glob("*.parquet")) == set(previous)


def test_whole_decimal_clocks_keep_later_pair_time_and_distinct_events(tmp_path):
    source = tmp_path / "capture.csv"
    source.write_text(
        f"{CAPTURE_HEADER},available_timestamp_ms\n"
        f"{CAPTURE_MS}.0,X,X,X,10,12,11,1,11,{CAPTURE_MS - 7}.00,7,1,3,0,7,"
        f"{CAPTURE_MS + 1}.000\n"
    )
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    register_basis_csv(catalog, source, output_dir=tmp_path / "parquet")
    sampled = datetime.fromtimestamp(CAPTURE_MS / 1000, UTC)
    available = sampled + timedelta(milliseconds=1)

    def query(source_id, at):
        return catalog.query_as_of(
            source_id, as_of=at, timestamp_column="ts_event",
            columns=("ts_event", "ts_available"),
        )

    for source_id, age in ((BOOK_SOURCE_ID, 3), (REFERENCE_SOURCE_ID, 7)):
        assert not query(source_id, available - timedelta(microseconds=1))
        assert query(source_id, available) == [{
            "ts_event": sampled - timedelta(milliseconds=age),
            "ts_available": available,
        }]


@pytest.mark.parametrize("boundary", [
    datetime(2026, 3, 8, 7, tzinfo=UTC),  # New York spring jump
    datetime(2026, 11, 1, 6, tzinfo=UTC),  # repeated hour
    datetime(2026, 12, 1, tzinfo=UTC),  # UTC midnight
])
def test_impossible_reference_receipt_cannot_refresh_either_side(tmp_path, boundary):
    from zoneinfo import ZoneInfo

    ny = ZoneInfo("America/New_York")
    source = tmp_path / "capture.csv"
    start = int(boundary.timestamp() * 1000)

    def row(offset, lag, age, available):
        at = boundary + timedelta(milliseconds=offset, microseconds=123)
        ms = start + offset
        return (
            f"{ms},X,X,X,10,12,11,1,11,{ms - lag},{lag},1,0,{age},{ms},"
            f"{at.astimezone(ny).isoformat()},{available}\n"
        )

    # Flat quotes. A stream row claims receipt 1 ms before the event. A later
    # genuine update spans the clock boundary, and its pair is published late.
    source.write_text(
        f"{CAPTURE_HEADER},observed_at_utc,available_timestamp_ms\n"
        + row(-4000, 0, 0, "")
        + row(0, 0, 1, "")
        + row(0, 0, 1, start)
        + row(1, 2, 2, start + 2)
    )
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    paths = register_basis_csv(catalog, source, output_dir=tmp_path / "parquet")
    for parquet in paths:
        assert duckdb.execute(
            "SELECT ts_available FROM read_parquet(?) WHERE capture_sequence IN (2, 3)",
            [str(parquet)],
        ).fetchall() == [(None,), (None,)]

    specs = (
        SnapshotSourceQuery(BOOK_SOURCE_ID, "ts_event", "instrument_id", ("capture_sequence",), "b."),
        SnapshotSourceQuery(
            REFERENCE_SOURCE_ID, "ts_event", "instrument_id", ("capture_sequence",), "r.",
        ),
    )
    builder = SnapshotBuilder(catalog)
    late = boundary + timedelta(milliseconds=2)
    for cutoff, seq, state in (
        (late - timedelta(microseconds=1), 1, DataQualityState.STALE),
        (late, 4, DataQualityState.HEALTHY),
    ):
        snap = builder.build("X.BINANCE", as_of=cutoff.astimezone(ny), sources=specs)
        assert snap.values == {"b.capture_sequence": seq, "r.capture_sequence": seq}
        assert [report.state for report in snap.quality] == [state, state]
        assert [report.state for report in catalog_health(catalog, as_of=cutoff)] == [state, state]


def test_reference_lag_must_match_the_original_clocks_for_both_sources(tmp_path):
    # Keep a valid row visible even if subsequent derived lags were altered,
    # rounded to a whole millisecond by type inference, or lost entirely.
    source = tmp_path / "mixed.csv"
    source.write_text(
        f"{CAPTURE_HEADER},available_timestamp_ms\n"
        + "".join(
            f"{CAPTURE_MS + i},X,X,X,10,12,11,1,11,{CAPTURE_MS + i - 10},{lag},"
            f"1,0,10,{i},{CAPTURE_MS + i}\n"
            for i, lag in enumerate(("10.000", "9", "11", "", "9.999999999999999999", "-1"))
        )
    )
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    paths = register_basis_csv(catalog, source, output_dir=tmp_path / "parquet")
    start = datetime.fromtimestamp(CAPTURE_MS // 1000, UTC)
    for path in paths:
        assert duckdb.execute(
            "SELECT ts_available FROM read_parquet(?) ORDER BY capture_sequence", [str(path)],
        ).fetchall() == [(start,)] + [(None,)] * 5
    for source_id in (BOOK_SOURCE_ID, REFERENCE_SOURCE_ID):
        assert catalog.query_as_of(
            source_id, as_of=start + timedelta(days=1), timestamp_column="ts_event",
            columns=("capture_sequence",),
        ) == [{"capture_sequence": 1}]


def test_receipt_age_cannot_put_the_book_before_the_epoch(tmp_path):
    source = tmp_path / "clock.csv"
    source.write_text(
        f"{CAPTURE_HEADER}\n"
        f"{CAPTURE_MS},X,X,X,10,12,11,1,11,{CAPTURE_MS},0,1,{CAPTURE_MS + 1},0,7\n"
    )
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    register_basis_csv(catalog, source, output_dir=tmp_path / "parquet")
    cutoff = datetime.fromtimestamp(CAPTURE_MS // 1000, UTC)
    assert [r.state for r in catalog_health(catalog, as_of=cutoff)] == [
        DataQualityState.UNAVAILABLE, DataQualityState.UNAVAILABLE,
    ]


@pytest.mark.parametrize(("raw", "output"), [
    ("symbol=Y", "quotes"),
    ("instrument_id=Y.BINANCE", "quotes"),
    ("bid=900", "quotes"),
    ("input", "instrument_id=Y.BINANCE"),
    ("input", "ts_event=2000-01-01"),
    ("input", "bid=900/reference_price=901"),
])
def test_hive_directories_cannot_change_verified_instruments_or_quotes(tmp_path, raw, output):
    path = tmp_path / raw / "capture.csv"
    path.parent.mkdir(parents=True)
    write_capture(path, 10)
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    register_basis_csv(catalog, path, output_dir=tmp_path / output)
    assert [i.instrument_id for i in catalog.list_instruments()] == ["X.BINANCE"]
    at = datetime.fromtimestamp(CAPTURE_MS / 1000, UTC)
    for key, field, price in (
        (BOOK_SOURCE_ID, "bid", 10), (REFERENCE_SOURCE_ID, "reference_price", 11),
    ):
        rows = catalog.query_as_of(
            key, as_of=at, timestamp_column="ts_event", instrument_column="instrument_id",
            instrument_id="X.BINANCE", columns=("instrument_id", field),
        )
        assert rows == [{"instrument_id": "X.BINANCE", field: price}]
