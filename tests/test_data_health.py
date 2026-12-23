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
