"""A local catalog must keep reading and writing its original database."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from quantos.data import AnalyticalCatalog, DataQualityState, DataSource
from quantos.data.catalog import SourceAvailabilityError
from quantos.data.fomc import FomcArchive
from quantos.evidence.fomc import FomcStatementEvidenceProvider, resolve_fomc_link

URI = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20200101a.htm"
AT = datetime(2020, 1, 1, tzinfo=UTC)
SOURCE = DataSource("fixture", "local", "quotes", "parquet")


def test_changing_directory_cannot_redirect_statement_reads_or_writes(tmp_path, monkeypatch):
    relative = Path("nested") / "catalog.duckdb"
    left, right = tmp_path / "first", tmp_path / "second"
    left.mkdir()
    right.mkdir()
    monkeypatch.chdir(left)
    catalog = AnalyticalCatalog(relative)
    archive = FomcArchive(catalog)
    first = archive.record(URI, b"<p>Original.</p>", published_at=AT, first_seen_at=AT)
    provider = FomcStatementEvidenceProvider(archive, URI, 1)
    link = provider.evidence_link(first.available_at)

    monkeypatch.chdir(right)
    other = FomcArchive(AnalyticalCatalog(relative))
    second = other.record(URI, b"<p>Other.</p>", published_at=AT, first_seen_at=AT)
    cutoff = max(first.available_at, second.available_at)
    (event,) = provider.collect_evidence(instrument="TEST", as_of=cutoff, context={})
    assert event.summary == "Original."
    assert event.metadata["raw_storage_path"] == catalog.path == str((left / relative).resolve())
    assert resolve_fomc_link(archive, link, as_of=cutoff) == event

    catalog.register_source(SOURCE)
    assert AnalyticalCatalog(catalog.path).get_source(SOURCE.source_id) == SOURCE
    assert not other.catalog.list_sources()


@pytest.mark.parametrize("name", [":memory:", ":memory:quantos-example", ""])
def test_memory_handles_do_not_become_files(tmp_path, monkeypatch, name):
    monkeypatch.chdir(tmp_path)
    catalog = AnalyticalCatalog(name)
    with catalog.connection() as con:
        assert con.execute("SELECT 1").fetchone() == (1,)
    assert catalog.path == name and not list(tmp_path.iterdir())


def test_missing_database_is_not_silently_recreated(tmp_path):
    path = tmp_path / "catalog.duckdb"
    catalog = AnalyticalCatalog(path)
    catalog.register_source(SOURCE)
    saved = path.rename(tmp_path / "saved.duckdb")
    with pytest.raises(SourceAvailabilityError):
        catalog.list_sources()
    assert not path.exists()
    assert AnalyticalCatalog(saved).list_sources() == [SOURCE]


def test_directory_alias_is_resolved_once_and_replacing_its_target_fails_closed(tmp_path):
    left, right, alias = tmp_path / "left", tmp_path / "right", tmp_path / "alias"
    name = "catalog.duckdb"
    original = AnalyticalCatalog(left / name)
    original.register_source(SOURCE)
    other = AnalyticalCatalog(right / name)
    try:
        alias.symlink_to(left, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlinks are unavailable")
    catalog = AnalyticalCatalog(str(alias / name))
    alias.unlink()
    alias.symlink_to(right, target_is_directory=True)
    assert catalog.list_sources() == [SOURCE]
    assert catalog.path == str((left / name).resolve())

    left.rename(tmp_path / "moved")
    left.symlink_to(right, target_is_directory=True)
    with pytest.raises(SourceAvailabilityError):
        catalog.register_source(SOURCE)
    assert not other.list_sources()


@pytest.mark.parametrize("redirect", ["different_path", "replacement"])
def test_existing_catalog_handle_refuses_another_database(tmp_path, redirect):
    path = tmp_path / "archive.duckdb"
    other = tmp_path / "other.duckdb"
    archive = FomcArchive(AnalyticalCatalog(path))
    archive.record(URI, b"<p>Original.</p>", published_at=AT, first_seen_at=AT)
    replacement = FomcArchive(AnalyticalCatalog(other))
    version = replacement.record(URI, b"<p>Other.</p>", published_at=AT, first_seen_at=AT)
    if redirect == "different_path":
        archive.catalog.path = replacement.catalog.path
        destination = other
    else:
        other.replace(path)
        destination = path
    with pytest.raises(SourceAvailabilityError):
        archive.as_of(URI, version.available_at)
    with pytest.raises(SourceAvailabilityError):
        archive.catalog.register_source(SOURCE)
    reopened = FomcArchive(AnalyticalCatalog(destination))
    assert reopened.as_of(URI, version.available_at) == version
    assert not reopened.catalog.list_sources()


def test_growing_and_checkpointing_the_original_database_is_allowed(tmp_path):
    catalog = AnalyticalCatalog(tmp_path / "growing.duckdb")
    with catalog.connection() as con:
        con.execute("CREATE TABLE fixture AS SELECT i FROM range(100000) t(i)")
        con.execute("CHECKPOINT")
    catalog.register_source(SOURCE)
    with catalog.connection() as con:
        assert con.execute("SELECT count(*) FROM fixture").fetchone() == (100000,)
    assert catalog.list_sources() == [SOURCE]


def _ticks(catalog, path, value):
    with catalog.connection() as con:
        con.execute(
            "CREATE TEMP TABLE ticks AS SELECT ? AS ts_event, ? AS ts_received, ? AS price",
            [AT, AT, value],
        )
        con.execute("COPY ticks TO ? (FORMAT PARQUET)", [str(path)])


def _latest(catalog, **kwargs):
    return catalog.query_as_of(
        SOURCE.source_id, as_of=AT, timestamp_column="ts_event", columns=("price",), **kwargs
    )


def test_relative_dataset_is_bound_at_registration_even_if_catalog_is_elsewhere(
    tmp_path, monkeypatch
):
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    relative = Path("ticks.parquet")
    left, right = tmp_path / "left", tmp_path / "right"
    left.mkdir()
    right.mkdir()
    _ticks(catalog, left / relative, 11)
    _ticks(catalog, right / relative, 99)
    monkeypatch.chdir(left)
    catalog.register_source(SOURCE, parquet_path=relative)
    assert _latest(catalog) == [{"price": 11}]
    registration = catalog.registered_sources()[SOURCE.source_id]
    monkeypatch.chdir(right)
    assert _latest(catalog) == [{"price": 11}]
    assert _latest(catalog, registration=registration) == [{"price": 11}]
    assert catalog.source_parquet_path(SOURCE.source_id) == str(left / relative)
    assert _latest(AnalyticalCatalog(catalog.path)) == [{"price": 11}]


def test_legacy_unanchored_dataset_is_unavailable_until_registered_again(tmp_path, monkeypatch):
    from quantos.data.health import catalog_health

    monkeypatch.chdir(tmp_path)
    catalog = AnalyticalCatalog("archive.duckdb")
    _ticks(catalog, tmp_path / "ticks.parquet", 99)
    catalog.register_source(SOURCE)
    with catalog.connection() as con:
        con.execute("UPDATE quantos_sources SET parquet_path = 'ticks.parquet'")
    with pytest.raises(SourceAvailabilityError, match="relative"):
        _latest(catalog)
    (health,) = catalog_health(catalog, as_of=AT)
    assert health.state == DataQualityState.UNAVAILABLE
    assert catalog.source_parquet_path(SOURCE.source_id) == "ticks.parquet"
    catalog.register_source(SOURCE, parquet_path=tmp_path / "ticks.parquet")
    assert _latest(catalog) == [{"price": 99}]


def test_anchoring_never_introduces_globs_or_weakens_a_digest_pin(tmp_path, monkeypatch):
    from dataclasses import replace

    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    folder = tmp_path / "literal[1]"
    folder.mkdir()
    monkeypatch.chdir(folder)
    with pytest.raises(SourceAvailabilityError, match="relative"):
        catalog.register_source(SOURCE, parquet_path="ticks.parquet")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SourceAvailabilityError, match="ambiguous"):
        catalog.register_source(SOURCE, parquet_path="~other/ticks.parquet")
    pinned = replace(SOURCE, metadata={"parquet_sha256": "1" * 64})
    with pytest.raises(SourceAvailabilityError, match="absolute"):
        catalog.register_source(pinned, parquet_path="ticks.parquet")
    assert not catalog.list_sources()


def test_only_local_relative_paths_get_a_directory_prefix(tmp_path, monkeypatch):
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    monkeypatch.chdir(tmp_path)
    # Test stored paths only. No network reads.
    uri = "https://example.invalid/fixture.parquet"
    for supplied, expected in (
        (uri, uri),
        ("~/ticks.parquet", Path.home() / "ticks.parquet"),
        ("./~/ticks.parquet", tmp_path / "~" / "ticks.parquet"),
        ("./~other/ticks.parquet", tmp_path / "~other" / "ticks.parquet"),
        ("prices/part-*.parquet", tmp_path / "prices" / "part-*.parquet"),
        ("alias/../ticks.parquet", tmp_path / "alias" / ".." / "ticks.parquet"),
    ):
        catalog.register_source(SOURCE, parquet_path=supplied)
        assert catalog.source_parquet_path(SOURCE.source_id) == str(expected)


def test_preserve_the_database_name_used_for_wal_recovery(tmp_path):
    import subprocess
    import sys

    original = tmp_path / "original.duckdb"
    alias = tmp_path / "alias.duckdb"
    AnalyticalCatalog(original)
    try:
        alias.symlink_to(original)
    except (OSError, NotImplementedError):
        pytest.skip("file symlinks are unavailable")
    archive = FomcArchive(AnalyticalCatalog(alias))
    # A committed transaction left in the WAL after the writer exits abruptly.
    writer = """import duckdb, os, sys
con = duckdb.connect(sys.argv[1])
con.execute("CREATE TABLE marker AS SELECT 17 AS n")
os._exit(0)
"""
    subprocess.run([sys.executable, "-c", writer, str(alias)], check=True, timeout=30)
    assert archive.raw_storage_path == archive.catalog.path
    with AnalyticalCatalog(archive.raw_storage_path).connection() as con:
        assert con.execute("SELECT n FROM marker").fetchall() == [(17,)]
    with archive.catalog.connection() as con:
        assert con.execute("SELECT n FROM marker").fetchall() == [(17,)]
