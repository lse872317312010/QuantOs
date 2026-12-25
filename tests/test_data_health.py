import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import pytest

from quantos.data import AnalyticalCatalog, DataQualityState, DataSource, catalog_health
from quantos.data.cli import main


def test_catalog_health_reports_latest_registered_parquet_event(tmp_path: Path) -> None:
    parquet = tmp_path / "source.parquet"
    con = duckdb.connect()
    try:
        con.execute(
            """
            COPY (
                SELECT TIMESTAMPTZ '2026-10-04 00:00:00+00' AS ts_event, 1.0 AS value
            ) TO ? (FORMAT PARQUET)
            """,
            [str(parquet)],
        )
    finally:
        con.close()

    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    catalog.register_source(
        DataSource(
            source_id="example",
            provider="test",
            dataset="example",
            source_type="parquet",
            expected_interval_s=10.0,
            metadata={"timestamp_column": "ts_event", "availability_column": "ts_event"},
        ),
        parquet_path=parquet,
    )

    reports = catalog_health(
        catalog,
        as_of=datetime(2026, 10, 4, 0, 0, 5, tzinfo=UTC),
    )
    assert len(reports) == 1
    assert reports[0].state is DataQualityState.HEALTHY
    assert reports[0].freshness_s == 5.0


@pytest.mark.parametrize(
    ("before", "at", "utc"),
    [
        ("2026-03-08T01:59:59.999999-05:00", "2026-03-08T03:00:00-04:00", "2026-03-08T07:00:00Z"),
        ("2026-11-01T01:30:00-04:00", "2026-11-01T01:30:00-05:00", "2026-11-01T06:30:00Z"),
        ("2026-11-30T23:59:59.999999Z", "2026-12-01T08:00:00+08:00", "2026-12-01T00:00:00Z"),
    ],
)
def test_health_cli_waits_for_receipt_across_offset_changes(
    tmp_path, monkeypatch, capsys, before, at, utc
):
    received = datetime.fromisoformat(utc)
    parquet = tmp_path / "source.parquet"
    with duckdb.connect() as db:
        db.sql(
            "SELECT ? AS ts_event, ? AS ts_received",
            params=[received - timedelta(hours=2), received],
        ).write_parquet(str(parquet))
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    catalog.register_source(
        DataSource("example", "test", "example", "parquet", expected_interval_s=1),
        parquet_path=parquet,
    )

    def health(cutoff):
        args = ["quantos-data", "--catalog", catalog.path, "health", "--as-of", cutoff]
        monkeypatch.setattr(sys, "argv", args)
        main()
        (report,) = json.loads(capsys.readouterr().out)
        return report

    assert health(before)["state"] == "UNAVAILABLE"
    report = health(at)
    assert report == health(utc)
    assert report["state"] == "STALE"
    assert report["freshness_s"] == 7200


@pytest.mark.parametrize("invalid", ["2026-11-01T01:30:00", "not-a-date"])
def test_invalid_health_cutoff_fails_before_opening_catalog(tmp_path, monkeypatch, capsys, invalid):
    path = tmp_path / "absent.duckdb"
    args = ["quantos-data", "--catalog", str(path), "health", "--as-of", invalid]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert "--as-of" in capsys.readouterr().err
    assert not path.exists()


def _health_cli(monkeypatch, capsys, path, *options, status=0):
    args = ["quantos-data", "--catalog", str(path), "health", *options]
    monkeypatch.setattr(sys, "argv", args)
    if status:
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == status
    else:
        main()
    return capsys.readouterr()


def test_health_tracks_each_instrument_even_if_both_sources_look_fresh(
    tmp_path, monkeypatch, capsys,
):
    from bstocks_alpha.data_plane import BOOK_SOURCE_ID, REFERENCE_SOURCE_ID, register_basis_csv

    cutoff = datetime(2026, 12, 24, tzinfo=UTC)
    millis = int(cutoff.timestamp() * 1000)
    capture = tmp_path / "pair.csv"
    capture.write_text(
        "observed_timestamp_ms,symbol,base_asset,inferred_underlying_ticker,bid,ask,mid,"
        "spread_bps,reference_price,reference_timestamp_ms,reference_lag_ms,"
        "external_calculation_id,book_age_ms,reference_receive_age_ms,book_update_id\n"
        f"{millis},AAABUSDT,AAAB,AAA,10,12,11,1,11,{millis - 5000},5000,1,0,0,42\n"
        f"{millis},BBBBUSDT,BBBB,BBB,10,12,11,1,11,{millis},0,1,5000,0,43\n"
    )
    catalog = AnalyticalCatalog(tmp_path / "pair.duckdb")
    register_basis_csv(catalog, capture, output_dir=tmp_path / "pq")
    at = ("--as-of", cutoff.isoformat())

    def statuses(*options, status=0):
        result = _health_cli(monkeypatch, capsys, catalog.path, *at, *options, status=status)
        return {row["source_id"]: row["state"] for row in json.loads(result.out)}

    both = {BOOK_SOURCE_ID: "HEALTHY", REFERENCE_SOURCE_ID: "HEALTHY"}
    assert statuses() == both
    target = ("--instrument", "AAABUSDT.BINANCE")
    pair = ("--source", BOOK_SOURCE_ID, "--source", REFERENCE_SOURCE_ID)
    assert statuses(*target, *pair, status=1) != both
    failure = _health_cli(
        monkeypatch, capsys, catalog.path, *at, *target, "--instrument", "BBBBUSDT.BINANCE",
        "--source", REFERENCE_SOURCE_ID, status=2,
    )
    assert "--instrument" in failure.err and not failure.out
    assert statuses("--instrument", "AAABUSDT.BINANCE", status=1) == {
        BOOK_SOURCE_ID: "HEALTHY", REFERENCE_SOURCE_ID: "STALE",
    }
    assert statuses("--instrument", "BBBBUSDT.BINANCE", status=1) == {
        BOOK_SOURCE_ID: "STALE", REFERENCE_SOURCE_ID: "HEALTHY",
    }
    assert statuses("--instrument", "AAABUSDT.BINANCE", "--source", BOOK_SOURCE_ID) == {
        BOOK_SOURCE_ID: "HEALTHY",
    }
    assert statuses("--instrument", "aaabusdt.binance", status=1) == {
        BOOK_SOURCE_ID: "UNAVAILABLE", REFERENCE_SOURCE_ID: "UNAVAILABLE",
    }
    assert statuses(
        "--instrument", "AAABUSDT.BINANCE", "--source", BOOK_SOURCE_ID,
        "--source", "missing", status=1,
    ) == {BOOK_SOURCE_ID: "HEALTHY", "missing": "UNAVAILABLE"}


def test_instrument_health_uses_visible_exact_text_ids_and_source_clocks(
    tmp_path, monkeypatch, capsys,
):
    when = datetime(2026, 11, 1, 6, tzinfo=UTC)
    catalog = AnalyticalCatalog(tmp_path / "text.duckdb")
    path = tmp_path / "events.parquet"
    with duckdb.connect() as db:
        db.sql(
            "SELECT '001' AS instrument_id, ? AS ts_event, ? AS ts_received",
            params=[when - timedelta(seconds=3), when],
        ).write_parquet(str(path))
    catalog.register_source(
        DataSource("s", "test", "events", "parquet", expected_interval_s=1.0),
        parquet_path=path,
    )
    options = ("--instrument", "001", "--as-of")

    def read(at, status):
        result = _health_cli(
            monkeypatch, capsys, catalog.path, *options, at, status=status,
        )
        report, = json.loads(result.out)
        assert report["metadata"]["instrument_id"] == "001"
        return report["state"]

    assert read("2026-11-01T01:59:59.999999-04:00", 1) == "UNAVAILABLE"
    assert read("2026-11-01T01:00:00-05:00", 0) == "HEALTHY"
    assert read("2026-11-01T01:00:00.000001-05:00", 1) == "STALE"
    report, = catalog_health(catalog, as_of=when, instrument_id="1")
    assert report.state is DataQualityState.UNAVAILABLE
    path.unlink()
    assert read(when.isoformat(), 1) == "UNAVAILABLE"


@pytest.mark.parametrize("projection", ["", "1 AS instrument_id,"])
def test_instrument_health_rejects_missing_or_nontext_identifier(tmp_path, projection):
    when = datetime(2026, 12, 24, tzinfo=UTC)
    path = tmp_path / "events.parquet"
    with duckdb.connect() as db:
        db.sql(
            f"SELECT {projection} ? AS ts_event, ? AS ts_received", params=[when, when],
        ).write_parquet(str(path))
    catalog = AnalyticalCatalog(tmp_path / "data.duckdb")
    catalog.register_source(
        DataSource("s", "test", "prices", "parquet", expected_interval_s=1.0),
        parquet_path=path,
    )
    report, = catalog_health(catalog, as_of=when, instrument_id="001")
    assert report.state is DataQualityState.UNAVAILABLE


def test_health_does_not_create_catalog_or_initialize_unrelated_file(tmp_path, monkeypatch, capsys):
    path = tmp_path / "absent" / "missing.duckdb"
    failure = _health_cli(monkeypatch, capsys, path, status=1)
    assert not path.parent.exists()
    assert failure.err and not failure.out
    other = tmp_path / "unrelated.duckdb"
    with duckdb.connect(str(other)) as db:
        db.execute("CREATE TABLE other (n INT)")
    before = other.read_bytes()
    failure = _health_cli(monkeypatch, capsys, other, "--instrument", "AAA", status=1)
    assert failure.err and not failure.out and str(other) not in failure.err
    assert other.read_bytes() == before


def test_scoped_health_cannot_pass_with_no_sources(tmp_path, monkeypatch, capsys):
    catalog = AnalyticalCatalog(tmp_path / "empty.duckdb")
    failure = _health_cli(monkeypatch, capsys, catalog.path, "--instrument", "AAA", status=1)
    assert json.loads(failure.out) == [] and failure.err
    source = _health_cli(monkeypatch, capsys, catalog.path, "--source", "missing", status=1)
    report, = json.loads(source.out)
    assert report["source_id"] == "missing" and report["state"] == "UNAVAILABLE"


def test_bad_source_metadata_cannot_hide_another_requested_source(tmp_path, monkeypatch, capsys):
    catalog = AnalyticalCatalog(tmp_path / "invalid.duckdb")
    catalog.register_source(DataSource("broken", "test", "prices", "parquet"))
    with catalog.connection() as db:
        db.execute("UPDATE quantos_sources SET metadata_json = '[]'")
    result = _health_cli(
        monkeypatch, capsys, catalog.path, "--source", "broken", "--source", "missing", status=1,
    )
    assert [(row["source_id"], row["state"]) for row in json.loads(result.out)] == [
        ("broken", "UNAVAILABLE"), ("missing", "UNAVAILABLE"),
    ]
    assert not result.err


@pytest.mark.parametrize("option,value", [
    ("--instrument", "  "), ("--source", ""), ("--as-of", "2026-11-01T01:00:00"),
    ("--as-of", "0001-01-01T00:00:00+10:00"),
])
def test_health_scope_validated_before_opening_any_file(
    tmp_path, monkeypatch, capsys, option, value,
):
    path = tmp_path / "absent.duckdb"
    result = _health_cli(monkeypatch, capsys, path, option, value, status=2)
    assert option in result.err and not path.exists()
