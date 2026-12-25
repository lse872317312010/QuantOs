from dataclasses import replace

import pytest

from bstocks_alpha.dataset import append_snapshot_csv
from bstocks_alpha.snapshot import BasisObservation


def observation() -> BasisObservation:
    return BasisObservation(
        observed_at_utc="2026-09-30T00:00:00+00:00",
        observed_timestamp_ms=200,
        symbol="SPYBUSDT",
        base_asset="SPYB",
        inferred_underlying_ticker="SPY",
        bid=100.0,
        ask=100.1,
        mid=100.05,
        spread_bps=9.995,
        reference_price=100.0,
        reference_timestamp_ms=123,
        reference_lag_ms=77,
        basis_bps=5.0,
        long_convergence_bps=-9.99000999,
        short_convergence_bps=0.0,
        gross_convergence_edge_bps=0.0,
        external_calculation_id=2,
    )


def test_append_snapshot_csv(tmp_path) -> None:
    target = tmp_path / "basis.csv"
    assert append_snapshot_csv([observation()], target) == 1
    assert append_snapshot_csv([observation()], target) == 1
    lines = target.read_text().splitlines()
    assert len(lines) == 3
    assert lines[0].startswith("observed_at_utc,observed_timestamp_ms,symbol")


def test_append_snapshot_csv_rejects_schema_mismatch(tmp_path) -> None:
    target = tmp_path / "basis.csv"
    target.write_text("old,header\n1,2\n")
    with pytest.raises(ValueError, match="schema mismatch"):
        append_snapshot_csv([observation()], target)


def test_append_to_old_stream_schema_preserves_provable_sample_time(tmp_path):
    from dataclasses import fields

    target = tmp_path / "old-stream.csv"
    sample = replace(observation(), book_update_id=19, available_timestamp_ms=200)
    old_columns = [field.name for field in fields(sample) if field.name != "available_timestamp_ms"]
    target.write_text(",".join(old_columns) + "\n")
    assert append_snapshot_csv([sample], target) == 1
    assert len(target.read_text().splitlines()[1].split(",")) == len(old_columns)
    with pytest.raises(ValueError, match="schema mismatch"):
        append_snapshot_csv([replace(sample, book_update_id=None)], target)


@pytest.mark.parametrize("bad_id", [True, -1, 1.5, "missing", 2**63])
def test_bad_update_id_cannot_discard_receipt_in_legacy_batch(tmp_path, bad_id):
    from dataclasses import fields

    sample = replace(observation(), book_update_id=19, available_timestamp_ms=200)
    target = tmp_path / "old.csv"
    columns = [f.name for f in fields(sample) if f.name != "available_timestamp_ms"]
    target.write_text(",".join(columns) + "\n")
    before = target.read_bytes()
    with pytest.raises(ValueError, match="schema mismatch"):
        append_snapshot_csv([sample, replace(sample, book_update_id=bad_id)], target)
    assert target.read_bytes() == before


@pytest.mark.parametrize("damage", [
    "header_only", "missing_lf", "partial", "partial_lf", "blank", "open_quote",
    "second_header", "mixed_terminators", "bare_cr", "extra_cr", "extra_header_cr",
])
def test_incomplete_capture_is_never_extended(tmp_path, damage):
    source = tmp_path / "stream.csv"
    append_snapshot_csv([observation()], source)
    header, row = source.read_bytes().splitlines(keepends=True)
    cases = {
        "header_only": header.rstrip(b"\r\n"),
        "missing_lf": header + row.rstrip(b"\r\n"),
        "partial": header + row[:60],
        "partial_lf": header + row[:60] + b"\r\n",
        "blank": header + row + b"\r\n",
        "open_quote": header + row + b'"unclosed\r\n',
        "second_header": header + row + header,
        "mixed_terminators": header + row.replace(b"\r\n", b"\n"),
        "bare_cr": header + row[:-1],
        "extra_cr": header + row[:-1] + b"\r\n",
        "extra_header_cr": header[:-1] + b"\r\n" + row,
    }
    original = cases[damage]
    source.write_bytes(original)
    with pytest.raises(ValueError, match="incomplete|malformed"):
        append_snapshot_csv([observation()], source)
    assert source.read_bytes() == original


@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize("ending", [b"\r\n", b"\n"])
def test_resume_capture_preserves_terminator_and_pair(tmp_path, legacy, ending):
    from datetime import datetime

    from bstocks_alpha.data_plane import paired_basis_queries, register_basis_csv
    from quantos.data import AnalyticalCatalog, SnapshotBuilder

    source = tmp_path / "stream.csv"
    pair = replace(
        observation(), observed_at_utc="1970-01-01T00:00:00.200123+00:00",
        book_update_id=19, available_timestamp_ms=200,
    )
    append_snapshot_csv([pair], source)
    rows = source.read_bytes().splitlines()
    if legacy:
        rows = [row.rsplit(b",", 1)[0] for row in rows]
    original = ending.join(rows) + ending
    source.write_bytes(original)
    assert append_snapshot_csv([pair], source) == 1
    assert source.read_bytes() == original + rows[-1] + ending
    catalog = AnalyticalCatalog(tmp_path / "sample.duckdb")
    register_basis_csv(catalog, source, output_dir=tmp_path / "quotes")
    snapshot = SnapshotBuilder(catalog).build(
        "SPYBUSDT.BINANCE", as_of=datetime.fromisoformat(pair.observed_at_utc),
        sources=paired_basis_queries(include_book_update_id=True),
    )
    assert snapshot.values["book.capture_sequence"] == snapshot.values["ref.capture_sequence"] == 2
    assert snapshot.values["book.book_update_id"] == 19


def test_simultaneous_creators_write_one_header(tmp_path, monkeypatch):
    import csv
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path
    from threading import Barrier

    target = tmp_path / "race.csv"
    gate = Barrier(2)
    original_open = Path.open

    def start_together(path, mode="r", *args, **kwargs):
        if path == target and mode.startswith("a"):
            gate.wait(timeout=10)
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", start_together)
    with ThreadPoolExecutor(max_workers=2) as workers:
        tasks = [
            workers.submit(append_snapshot_csv, [replace(observation(), book_update_id=n)], target)
            for n in (11, 12)
        ]
        assert [task.result(timeout=15) for task in tasks] == [1, 1]
    with target.open(newline="", encoding="utf-8") as f:
        assert sorted(row["book_update_id"] for row in csv.DictReader(f)) == ["11", "12"]


def test_resume_with_long_quoted_fields_and_encode_error(tmp_path):
    import csv
    from io import DEFAULT_BUFFER_SIZE

    source = tmp_path / "wide.csv"
    wide = replace(observation(), symbol='AB,"C"' + "d" * DEFAULT_BUFFER_SIZE)
    assert append_snapshot_csv([wide], source) == 1
    assert append_snapshot_csv([observation()], source) == 1
    with source.open(newline="", encoding="utf-8") as f:
        assert [row["symbol"] for row in csv.DictReader(f)] == [wide.symbol, observation().symbol]

    previous = source.read_bytes()
    with pytest.raises(UnicodeError):
        append_snapshot_csv([wide, replace(observation(), symbol="\ud800")], source)
    assert source.read_bytes() == previous


@pytest.mark.parametrize("invalid", ["AB\nCD", "AB\rCD", "AB\r\nCD"])
def test_refuse_multiline_values_before_writing_any_part_of_batch(tmp_path, invalid):
    target = tmp_path / "one-line.csv"
    batch = [observation(), replace(observation(), base_asset=invalid)]
    with pytest.raises(ValueError, match="single line"):
        append_snapshot_csv(batch, target)
    assert not target.exists()


def test_busy_capture_times_out_without_dropping_or_duplicating_rows(tmp_path, monkeypatch):
    from bstocks_alpha import dataset

    target = tmp_path / "busy.csv"
    append_snapshot_csv([observation()], target)
    original = target.read_bytes()
    monkeypatch.setattr(dataset, "_LOCK_TIMEOUT_S", 0)
    with target.open("a+b") as other:
        dataset._lock_writer(other)
        with pytest.raises(TimeoutError, match="busy"):
            append_snapshot_csv([observation()], target)
    assert target.read_bytes() == original
    assert append_snapshot_csv([observation()], target) == 1


def test_nonregular_output_cannot_report_a_written_sample():
    import os

    with pytest.raises(ValueError, match="regular"):
        append_snapshot_csv([observation()], os.devnull)


def test_writer_cannot_create_a_tail_it_cannot_parse(tmp_path):
    import csv

    target = tmp_path / "limit.csv"
    with pytest.raises(ValueError, match="field size"):
        append_snapshot_csv([replace(observation(), symbol="a" * (csv.field_size_limit() + 1))],
                            target)
    assert not target.exists()


def test_replaced_path_while_acquiring_lock_cannot_report_success(tmp_path, monkeypatch):
    import os

    from bstocks_alpha import dataset

    if os.name == "nt":
        pytest.skip("Windows does not allow renaming the open file")
    target, old = tmp_path / "active.csv", tmp_path / "rotated.csv"
    append_snapshot_csv([observation()], target)
    original = target.read_bytes()
    lock = dataset._lock_writer

    def rotate(handle):
        target.rename(old)
        target.touch()
        lock(handle)

    monkeypatch.setattr(dataset, "_lock_writer", rotate)
    with pytest.raises(OSError, match="changed"):
        append_snapshot_csv([observation()], target)
    assert target.read_bytes() == b""
    assert old.read_bytes() == original
