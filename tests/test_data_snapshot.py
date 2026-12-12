from datetime import UTC, datetime
from pathlib import Path

import duckdb
import pytest

from quantos.data import (
    AnalyticalCatalog,
    DataQualityState,
    DataSource,
    SnapshotBuilder,
    SnapshotSourceQuery,
    catalog_health,
)


def write_parquet(path: Path, sql: str) -> None:
    con = duckdb.connect()
    try:
        con.execute(f"COPY ({sql}) TO ? (FORMAT PARQUET)", [str(path)])
    finally:
        con.close()


def test_snapshot_builder_combines_two_sources_without_future_leakage(tmp_path: Path) -> None:
    book = tmp_path / "book.parquet"
    reference = tmp_path / "reference.parquet"
    write_parquet(
        book,
        """
        SELECT *, ts_event AS ts_received FROM (
            VALUES
                ('SPYBUSDT.BINANCE', TIMESTAMPTZ '2026-10-04 00:00:00+00', 100.0, 100.2),
                ('SPYBUSDT.BINANCE', TIMESTAMPTZ '2026-10-04 00:00:03+00', 103.0, 103.2)
        ) AS t(instrument_id, ts_event, bid, ask)
        """,
    )
    write_parquet(
        reference,
        """
        SELECT *, ts_event AS ts_received FROM (
            VALUES
                ('SPYBUSDT.BINANCE', TIMESTAMPTZ '2026-10-04 00:00:01+00', 100.1),
                ('SPYBUSDT.BINANCE', TIMESTAMPTZ '2026-10-04 00:00:04+00', 104.1)
        ) AS t(instrument_id, ts_event, reference_price)
        """,
    )

    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    catalog.register_source(
        DataSource(
            source_id="binance.book",
            provider="binance",
            dataset="bookTicker",
            source_type="parquet",
            expected_interval_s=5.0,
        ),
        parquet_path=book,
    )
    catalog.register_source(
        DataSource(
            source_id="binance.reference",
            provider="binance",
            dataset="referencePrice",
            source_type="parquet",
            expected_interval_s=5.0,
        ),
        parquet_path=reference,
    )

    snapshot = SnapshotBuilder(catalog).build(
        "SPYBUSDT.BINANCE",
        as_of=datetime(2026, 10, 4, 0, 0, 2, tzinfo=UTC),
        sources=(
            SnapshotSourceQuery(
                source_id="binance.book",
                timestamp_column="ts_event",
                instrument_column="instrument_id",
                value_columns=("bid", "ask"),
                prefix="book_",
            ),
            SnapshotSourceQuery(
                source_id="binance.reference",
                timestamp_column="ts_event",
                instrument_column="instrument_id",
                value_columns=("reference_price",),
            ),
        ),
    )

    assert float(snapshot.values["book_bid"]) == 100.0
    assert float(snapshot.values["book_ask"]) == 100.2
    assert float(snapshot.values["reference_price"]) == 100.1
    assert snapshot.source_ids == ("binance.book", "binance.reference")
    assert all(report.state is DataQualityState.HEALTHY for report in snapshot.quality)


def test_snapshot_builder_marks_unregistered_source_unavailable(tmp_path: Path) -> None:
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    snapshot = SnapshotBuilder(catalog).build(
        "SPYBUSDT.BINANCE",
        as_of=datetime(2026, 10, 4, tzinfo=UTC),
        sources=(
            SnapshotSourceQuery(
                source_id="missing",
                timestamp_column="ts_event",
                instrument_column="instrument_id",
                value_columns=("mid",),
            ),
        ),
    )
    assert snapshot.source_ids == ()
    assert snapshot.quality[0].state is DataQualityState.UNAVAILABLE


def test_legacy_event_only_source_cannot_leak_into_snapshot_or_health(tmp_path: Path):
    cutoff = datetime(2026, 10, 4, tzinfo=UTC)
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    path = tmp_path / "old.parquet"
    write_parquet(path, "SELECT 'X' AS id, TIMESTAMPTZ '2026-10-03 00:00:00+00' AS ts_event, 10 AS px")
    catalog.register_source(DataSource("old", "test", "quotes", "parquet"), parquet_path=path)
    with pytest.raises(ValueError, match="ts_received"):
        catalog.query_as_of("old", as_of=cutoff, timestamp_column="ts_event")
    catalog.register_source(
        DataSource("local", "test", "local observations", "parquet", metadata={"availability_column": "ts_event"}),
        parquet_path=path,
    )
    sources = tuple(SnapshotSourceQuery(key, "ts_event", "id", ("px",), key + "_") for key in ("old", "local"))
    snap = SnapshotBuilder(catalog).build("X", as_of=cutoff, sources=sources)
    assert snap.values == {"local_px": 10}
    assert snap.source_ids == ("local",)
    assert "ts_received" in snap.quality[0].issues[0]
    health = {report.source_id: report.state for report in catalog_health(catalog, as_of=cutoff)}
    assert health == {"old": DataQualityState.UNAVAILABLE, "local": DataQualityState.HEALTHY}


@pytest.mark.parametrize("order", [("left", "right"), ("right", "left")])
def test_snapshot_requires_distinct_keys_for_two_healthy_sources(tmp_path: Path, order) -> None:
    cutoff = datetime(2026, 10, 4, tzinfo=UTC)
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    for name, price in (("left", 10), ("right", 20)):
        path = tmp_path / f"{name}.parquet"
        write_parquet(
            path,
            f"""
            SELECT 'X' AS id, {price} AS mid,
                   TIMESTAMPTZ '2026-10-04 00:00:00+00' AS ts_event, ts_event AS ts_received
            """,
        )
        catalog.register_source(
            DataSource(name, "fixture", "quotes", "parquet", expected_interval_s=5),
            parquet_path=path,
        )

    builder = SnapshotBuilder(catalog)
    distinct = tuple(
        SnapshotSourceQuery(name, "ts_event", "id", ("mid",), name + "_") for name in order
    )
    snapshot = builder.build("X", as_of=cutoff, sources=distinct)
    assert snapshot.values == {"left_mid": 10, "right_mid": 20}
    assert snapshot.source_ids == order
    assert all(report.state is DataQualityState.HEALTHY for report in snapshot.quality)

    ambiguous = tuple(SnapshotSourceQuery(name, "ts_event", "id", ("mid",)) for name in order)
    with pytest.raises(ValueError, match="duplicate snapshot field: mid"):
        builder.build("X", as_of=cutoff, sources=ambiguous)


@pytest.mark.parametrize(
    "sources",
    [
        (SnapshotSourceQuery("missing", "ts", "id", ("mid", "mid"), "book_"),),
        (
            SnapshotSourceQuery("a", "ts", "id", ("mid",), "book_"),
            SnapshotSourceQuery("b", "ts", "id", ("book_mid",)),
        ),
    ],
)
def test_snapshot_key_conflicts_are_rejected_before_catalog_access(
    tmp_path: Path, monkeypatch, sources,
) -> None:
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")

    def unexpected_lookup(*args, **kwargs):
        pytest.fail("ambiguous output keys must not depend on data availability")

    monkeypatch.setattr(AnalyticalCatalog, "registered_sources", unexpected_lookup)
    with pytest.raises(ValueError, match="duplicate snapshot field: book_mid"):
        SnapshotBuilder(catalog).build(
            "X", as_of=datetime(2026, 10, 4, tzinfo=UTC), sources=sources,
        )
