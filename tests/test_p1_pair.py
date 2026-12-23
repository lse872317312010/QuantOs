"""Isolated synthetic inputs. Never exercise success using the real CSV pin."""

import json
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from pathlib import Path

import pytest

from quantos.data import AnalyticalCatalog, fomc
from quantos.evidence.fomc import FomcStatementEvidenceProvider


@pytest.fixture
def probe(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import verify_p1_pair

    return verify_p1_pair


@pytest.fixture
def pair(probe, tmp_path, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return probe.RECORDED.astimezone(tz)

    monkeypatch.setattr(fomc, "datetime", Clock)
    db = tmp_path / "statements.duckdb"
    archive = fomc.FomcArchive(AnalyticalCatalog(db))
    body = b"".join(f"<p>Fixture {n}</p>".encode() for n in range(1, 6))
    v = archive.record(probe.URI, body, published_at=probe.PUBLISHED, first_seen_at=probe.SEEN)
    monkeypatch.setattr(probe, "BODY_SHA", v.version_id)
    ids = {
        n: FomcStatementEvidenceProvider(archive, probe.URI, n)
        .evidence_link(probe.CUTOFF)
        .evidence_id
        for n in (1, 2, 5)
    }
    monkeypatch.setattr(probe, "CITATIONS", ids)
    monkeypatch.setattr(probe, "PARAGRAPH_SHA", {
        n: sha256(f"Fixture {n}".encode()).hexdigest() for n in ids
    })
    csv = tmp_path / "live_snapshot.csv"
    csv.write_bytes(
        b"observed_timestamp_ms,symbol,base_asset,inferred_underlying_ticker,bid,ask,mid,"
        b"spread_bps,reference_price,reference_timestamp_ms,reference_lag_ms,"
        b"external_calculation_id,book_age_ms,reference_receive_age_ms,book_update_id,"
        b"observed_at_utc,available_timestamp_ms\n"
        b"1796021168774,SPYBUSDT,SPY,SPY,10,12,11,1818.18,11,1796021167474,1300,"
        b"1,150,0,,2026-11-30T14:46:08.774783+08:00,1796021168774\n"
    )
    monkeypatch.setattr(probe, "EXPECTED", {"bid": 10, "ask": 12, "reference_price": 11})
    pin_csv(probe, csv, monkeypatch)
    return db, csv


def pin_csv(probe, csv, monkeypatch):
    monkeypatch.setattr(probe, "CSV_SIZE", csv.stat().st_size)
    monkeypatch.setattr(probe, "CSV_SHA", sha256(csv.read_bytes()).hexdigest())


def test_missing_or_substitute_files_never_create_an_archive(probe, tmp_path):
    with pytest.raises(ValueError, match="statements.duckdb, live_snapshot.csv"):
        probe.verify(tmp_path)
    assert not list(tmp_path.iterdir())
    (tmp_path / "statements.duckdb").touch()
    (tmp_path / "live_snapshot.csv").write_bytes(b"x" * 576)
    with pytest.raises(ValueError, match="SHA-256"):
        probe.verify(tmp_path)


def test_isolated_replay_keeps_originals_and_reports_both_ages(probe, tmp_path, pair):
    before = {p: p.read_bytes() for p in pair}
    result = probe.verify(tmp_path)
    assert result["as_of"] == "2026-11-30T06:46:08.775000+00:00"
    assert set(result["statement"]["paragraph_ids"]) == {1, 2, 5}
    assert result["statement"]["paragraph_sha256"] == probe.PARAGRAPH_SHA
    assert "Fixture" not in json.dumps(result)
    assert result["market"]["values"] == {"bid": 10, "ask": 12, "reference_price": 11}
    assert result["market"]["capture_sequence"] == 1
    assert result["market"]["book_age_ms"] == 150
    assert result["market"]["reference_receive_age_ms"] == 0
    assert result["market"]["reference_lag_ms"] == 1300
    assert result["market"]["freshness_s"] == {
        "binance.bstocks.book": 0.151,
        "binance.bstocks.reference": 1.301,
    }
    assert result["market"]["fixed_input_after_30s"] == ["STALE", "STALE"]
    assert {p: p.read_bytes() for p in tmp_path.iterdir()} == before


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        (b".774783", b".774782", "before capture"),
        (b".774783", b".774784", "pair unavailable"),
        (b".774783", b".7747839", "pair unavailable"),
        (b",10,12,", b",10,13,", "pair unavailable"),
        (b",150,0,", b",149,0,", "event clocks"),
    ],
)
def test_snapshot_must_match_even_after_byte_check(
    probe, tmp_path, pair, monkeypatch, old, new, reason
):
    _, csv = pair
    csv.write_bytes(csv.read_bytes().replace(old, new))
    pin_csv(probe, csv, monkeypatch)
    with pytest.raises(ValueError, match=reason):
        probe.verify(tmp_path)


def test_uncheckpointed_or_changed_statement_blocks_pair(probe, tmp_path, pair):
    db, _ = pair
    wal = db.with_suffix(".duckdb.wal")
    wal.touch()
    with pytest.raises(ValueError, match="checkpoint"):
        probe.verify(tmp_path)
    wal.unlink()
    with AnalyticalCatalog(db).connection() as con:
        con.execute("UPDATE quantos_fomc_statements SET first_seen_at = published_at")
    with pytest.raises(ValueError, match="unexpected active"):
        probe.verify(tmp_path)


def test_wrong_citation_blocks_pair(probe, tmp_path, pair, monkeypatch):
    monkeypatch.setitem(probe.CITATIONS, 5, probe.CITATIONS[2])
    with pytest.raises(ValueError, match="paragraph 5"):
        probe.verify(tmp_path)


def test_copy_race_aborts_before_loading_database(probe, tmp_path, pair, monkeypatch):
    copyfile = probe.shutil.copyfile

    def concurrent_write(source, target):
        copyfile(source, target)
        source.with_suffix(".duckdb.wal").touch()

    monkeypatch.setattr(probe.shutil, "copyfile", concurrent_write)
    with pytest.raises(ValueError, match="changed during copy"):
        probe.verify(tmp_path)


def test_revision_at_cutoff_cannot_be_hidden_by_pinned_id(probe, tmp_path, pair, monkeypatch):
    db, _ = pair

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return probe.CUTOFF.astimezone(tz)

    monkeypatch.setattr(fomc, "datetime", Clock)
    archive = fomc.FomcArchive(AnalyticalCatalog(db))
    archive.record(
        probe.URI,
        b"<p>Replacement.</p>",
        published_at=probe.PUBLISHED,
        first_seen_at=probe.CUTOFF,
        supersedes_version_id=probe.BODY_SHA,
    )
    with pytest.raises(ValueError, match="unexpected active"):
        probe.verify(tmp_path)


@pytest.mark.parametrize("source_id", ["binance.bstocks.book", "binance.bstocks.reference"])
def test_pair_requires_capture_digest_on_both_registrations(
    probe, tmp_path, pair, monkeypatch, source_id,
):
    register = probe.register_basis_csv

    def wrong_source(catalog, *args, **kwargs):
        paths = register(catalog, *args, **kwargs)
        with catalog.connection() as db:
            db.execute(
                "UPDATE quantos_sources SET metadata_json = "
                "json_merge_patch(metadata_json, ?) WHERE source_id = ?",
                ['{"capture_sha256":"other"}', source_id],
            )
        return paths

    monkeypatch.setattr(probe, "register_basis_csv", wrong_source)
    with pytest.raises(ValueError, match="capture SHA-256"):
        probe.verify(tmp_path)


def test_report_measures_one_replay_without_changing_default_output(
    probe, tmp_path, pair, capsys, monkeypatch
):
    assert probe.main([str(tmp_path)]) == 0
    default = json.loads(capsys.readouterr().out)
    assert default["scope"] == "issue-23-same-cutoff-only"
    monkeypatch.setattr(probe, "perf_counter_ns", iter([100, 142]).__next__)
    monkeypatch.setattr(probe, "process_time_ns", iter([7, 60]).__next__)
    assert probe.main(["--report", str(tmp_path)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["result"] == default
    assert report["exit_code"] == 0 and report["error"] is None
    assert report["elapsed_ns"] == 42
    assert report["process_cpu_ns"] == 53
    assert report["unmeasured"] == [
        "original_capture", "network", "human_review", "monetary_cost"
    ]


@pytest.mark.parametrize("present", [False, True])
def test_report_distinguishes_missing_and_rejected_inputs(probe, tmp_path, capsys, present):
    (tmp_path / "statements.duckdb").touch()
    if present:
        (tmp_path / "live_snapshot.csv").write_bytes(b"x" * probe.CSV_SIZE)
    assert probe.main(["--report", str(tmp_path)]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["result"] is None and report["exit_code"] == 2
    assert report["elapsed_ns"] >= 0 and report["process_cpu_ns"] >= 0
    if present:
        assert report["error"] == {"type": "ValueError"}
    else:
        assert report["error"] == {"type": "MissingOriginals", "missing": ["live_snapshot.csv"]}


def test_report_keeps_io_failure_without_disclosing_local_path(
    probe, tmp_path, capsys, monkeypatch
):
    def fail(folder, *, check_page):
        raise OSError(f"read failed in {folder}")

    monkeypatch.setattr(probe, "verify", fail)
    assert probe.main(["--report", str(tmp_path)]) == 1
    output = capsys.readouterr()
    assert not output.err and str(tmp_path) not in output.out
    report = json.loads(output.out)
    assert report["exit_code"] == 1 and report["result"] is None
    assert report["error"] == {"type": "OSError"}


@pytest.fixture
def page(probe, tmp_path, pair, monkeypatch):
    db, _ = pair
    archive = fomc.FomcArchive(AnalyticalCatalog(db))
    body = archive.as_of(probe.URI, probe.CUTOFF).raw_body
    prefix = "审计副本\r\n".encode()
    data = prefix + body + b"\r\nprivate footer"
    path = tmp_path / "statement.html"
    path.write_bytes(data)
    monkeypatch.setattr(probe, "PAGE_SIZE", len(data))
    monkeypatch.setattr(probe, "PAGE_SHA", sha256(data).hexdigest())
    monkeypatch.setattr(probe, "BODY_START", len(prefix))
    monkeypatch.setattr(probe, "BODY_END", len(prefix) + len(body))
    return path


def test_page_replay_checks_original_byte_range_without_exporting_text(
    probe, tmp_path, page, capsys,
):
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}
    assert probe.main(["--report", "--check-page", str(tmp_path)]) == 0
    output = capsys.readouterr()
    assert not output.err
    assert all(value not in output.out for value in ("private footer", "Fixture", str(tmp_path)))
    statement = json.loads(output.out)["result"]["statement"]
    assert statement["source_page"] == {
        "sha256": sha256(page.read_bytes()).hexdigest(),
        "size_bytes": page.stat().st_size,
        "body_start": probe.BODY_START,
        "body_end_exclusive": probe.BODY_END,
        "attribution": fomc.ATTRIBUTION,
        "license_uri": fomc.LICENSE_URI,
    }
    assert set(statement["paragraph_ids"]) == {"1", "2", "5"}
    assert {p: p.read_bytes() for p in tmp_path.iterdir()} == before


@pytest.mark.parametrize("damage", ["append", "truncate", "outside", "offset", "body"])
def test_page_or_slice_mismatch_cannot_be_reported_as_a_verified_pair(
    probe, tmp_path, page, capsys, monkeypatch, damage,
):
    data = page.read_bytes()
    if damage == "append":
        page.write_bytes(data + b"x")
    elif damage == "truncate":
        page.write_bytes(data[:-1])
    elif damage == "outside":
        page.write_bytes(data[:-1] + b"!")
    elif damage == "offset":
        monkeypatch.setattr(probe, "BODY_START", probe.BODY_START + 1)
        monkeypatch.setattr(probe, "BODY_END", probe.BODY_END + 1)
    else:
        # An independently pinned page still has to match the actual archive bytes.
        changed = data.replace(b"Fixture 1", b"Fixture X")
        page.write_bytes(changed)
        monkeypatch.setattr(probe, "PAGE_SHA", sha256(changed).hexdigest())
    assert probe.main(["--report", "--check-page", str(tmp_path)]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["error"]["type"] == "PageMismatch"
    assert report["result"] is None


def test_page_audit_is_explicit_and_never_substitutes_for_missing_input(
    probe, tmp_path, pair, capsys,
):
    assert "source_page" not in probe.verify(tmp_path)["statement"]
    assert probe.main(["--check-page", "--report", str(tmp_path)]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["error"] == {"type": "MissingOriginals", "missing": ["statement.html"]}
    assert report["result"] is None
    assert not (tmp_path / "statement.html").exists()


@pytest.mark.parametrize("number", [1, 2, 5])
def test_same_body_and_citation_do_not_mask_extraction_drift(
    probe, tmp_path, pair, monkeypatch, number,
):
    paragraph = fomc.StatementVersion.paragraph

    def shifted(version, n):
        return paragraph(version, 3 if n == number else n)

    monkeypatch.setattr(fomc.StatementVersion, "paragraph", shifted)
    # The provider's ID depends on the extractor version, not its actual output.
    archive = fomc.FomcArchive(AnalyticalCatalog(pair[0]))
    provider = FomcStatementEvidenceProvider(archive, probe.URI, number)
    assert provider.evidence_link(probe.CUTOFF).evidence_id == probe.CITATIONS[number]
    with pytest.raises(ValueError, match=f"paragraph {number}"):
        probe.verify(tmp_path)


@pytest.mark.parametrize("damage", ["summary", "id", "time", "role", "missing", "duplicate"])
def test_misleading_review_evidence_blocks_report_without_leaking_text(
    probe, tmp_path, pair, monkeypatch, damage,
):
    collect = FomcStatementEvidenceProvider.collect_evidence

    def altered(provider, **kwargs):
        rows = collect(provider, **kwargs)
        if provider.paragraph_number != 2:
            return rows
        row, = rows
        if damage == "summary":
            return (replace(row, summary="private wrong text"),)
        if damage == "id":
            return (replace(row, metadata={**row.metadata, "evidence_id": probe.CITATIONS[1]}),)
        if damage == "role":
            return (replace(row, metadata={**row.metadata, "role": "SUPPORTS"}),)
        if damage == "time":
            return (replace(row, available_at=probe.SEEN),)
        return () if damage == "missing" else rows * 2

    monkeypatch.setattr(FomcStatementEvidenceProvider, "collect_evidence", altered)
    code, report = probe.measured_replay(tmp_path)
    assert code == 2 and report["result"] is None
    assert report["error"] == {"type": "ValueError"}
    assert "private wrong text" not in json.dumps(report)


def test_identical_prices_and_freshness_cannot_hide_mixed_capture_rows(
    probe, tmp_path, pair, monkeypatch,
):
    _, csv = pair
    # At the same sampling instant, the second book wins the sequence tie,
    # but its reference event is older. The latest reference comes from row one.
    row = csv.read_bytes().splitlines()[1]
    later = row.replace(b"1796021167474,1300", b"1796021167473,1301")
    csv.write_bytes(csv.read_bytes() + later + b"\n")
    pin_csv(probe, csv, monkeypatch)
    with pytest.raises(ValueError, match="capture sequence"):
        probe.verify(tmp_path)


@pytest.mark.parametrize(("old", "new", "reason"), [
    (b",150,0,", b",150,1,", "event clocks"),
    # Inconsistent lag is now blocked during CSV import, before the final clock check.
    (b",1300,", b",1301,", "pair unavailable, unhealthy or different"),
])
def test_reference_clocks_checked_even_when_event_time_matches(
    probe, tmp_path, pair, monkeypatch, old, new, reason,
):
    _, csv = pair
    csv.write_bytes(csv.read_bytes().replace(old, new))
    pin_csv(probe, csv, monkeypatch)
    with pytest.raises(ValueError, match=reason):
        probe.verify(tmp_path)


def test_replay_still_checks_lag_after_a_valid_import(probe, tmp_path, pair, monkeypatch):
    original = probe.SnapshotBuilder.build

    def changed_projection(*args, **kwargs):
        snap = original(*args, **kwargs)
        if snap.values:
            return replace(snap, values={**snap.values, "ref.reference_lag_ms": 1301})
        return snap

    monkeypatch.setattr(probe.SnapshotBuilder, "build", changed_projection)
    with pytest.raises(ValueError, match="event clocks"):
        probe.verify(tmp_path)


def test_identical_replacement_between_capture_and_cutoff_is_not_the_fixed_pair(
    probe, tmp_path, pair, monkeypatch,
):
    _, csv = pair
    row = csv.read_bytes().splitlines()[1]
    csv.write_bytes(csv.read_bytes() + row.replace(b".774783", b".774784") + b"\n")
    pin_csv(probe, csv, monkeypatch)
    with pytest.raises(ValueError, match="pair unavailable, unhealthy or different"):
        probe.verify(tmp_path)


@pytest.mark.parametrize("first", ["other-instrument", "older-event", "same-event"])
def test_equal_sequences_must_identify_the_selected_csv_record(
    probe, tmp_path, pair, monkeypatch, first,
):
    _, csv = pair
    header, row = csv.read_bytes().splitlines()
    decoy = row
    if first == "other-instrument":
        decoy = row.replace(b"SPYBUSDT", b"OTHERUSDT")
    elif first == "older-event":
        decoy = row.replace(b"1796021167474,1300", b"1796021167473,1301")
    # With equal events and availability the higher sequence wins both ties.
    other = row.replace(b"SPYBUSDT", b"OTHERUSDT")
    csv.write_bytes(b"\n".join((header, decoy, row, other)) + b"\n")
    pin_csv(probe, csv, monkeypatch)
    assert probe.verify(tmp_path)["market"]["capture_sequence"] == 2
    original = probe.SnapshotBuilder.build

    def wrong_record(*args, **kwargs):
        snap = original(*args, **kwargs)
        if not snap.values:
            return snap
        values = {**snap.values, "book.capture_sequence": 1, "ref.capture_sequence": 1}
        return replace(snap, values=values)

    monkeypatch.setattr(probe.SnapshotBuilder, "build", wrong_record)
    with pytest.raises(ValueError, match="capture sequence"):
        probe.verify(tmp_path)


def test_unchanged_health_labels_cannot_hide_a_changed_freshness_limit(
    probe, tmp_path, pair, monkeypatch,
):
    register = probe.register_basis_csv

    def slow_feed(catalog, *args, **kwargs):
        paths = register(catalog, *args, **kwargs)
        with catalog.connection() as db:
            db.execute("UPDATE quantos_sources SET expected_interval_s = 2")
        return paths

    monkeypatch.setattr(probe, "register_basis_csv", slow_feed)
    with pytest.raises(ValueError, match="source interval"):
        probe.verify(tmp_path)


def test_quarantined_rows_cannot_replace_the_original_sequence(probe, tmp_path, pair, monkeypatch):
    _, csv = pair
    header, row = csv.read_bytes().splitlines()
    whole = row.replace(b",1300,", b",1300.00,")
    submicrosecond = row.replace(b".774783", b".7747839")
    malformed_lag = row.replace(b",1300,", b",1.3e3,")
    csv.write_bytes(b"\n".join((header, row, whole, submicrosecond, malformed_lag)) + b"\n")
    pin_csv(probe, csv, monkeypatch)
    assert probe.verify(tmp_path)["market"]["capture_sequence"] == 2


@pytest.mark.parametrize("damage", [
    "instrument", "cutoff", "sources", "early-age", "capture-event", "quality-cutoff",
    "late-age", "missing-sequence", "missing-receipt",
])
def test_correct_prices_cannot_certify_a_mismatched_snapshot(
    probe, tmp_path, pair, monkeypatch, damage,
):
    original = probe.SnapshotBuilder.build

    def altered(*args, **kwargs):
        snap = original(*args, **kwargs)
        book, ref = snap.quality
        if snap.as_of < probe.CAPTURE and damage == "early-age":
            book = replace(book, freshness_s=0)
        if snap.as_of == probe.CAPTURE:
            if damage == "capture-event":
                book = replace(book, last_event_at=book.last_event_at - probe.TICK)
            if damage == "sources":
                return replace(snap, source_ids=snap.source_ids[:1])
        if snap.as_of == probe.CUTOFF:
            if damage == "instrument":
                return replace(snap, instrument_id="OTHERUSDT.BINANCE")
            if damage == "cutoff":
                return replace(snap, as_of=snap.as_of + probe.TICK)
            if damage == "quality-cutoff":
                ref = replace(ref, as_of=probe.CAPTURE)
            # A presence flag substituted for an observation compares equal to 1 or 0.
            if damage == "missing-sequence":
                return replace(snap, values={**snap.values, "ref.capture_sequence": True})
            if damage == "missing-receipt":
                return replace(snap, values={**snap.values, "ref.reference_receive_age_ms": False})
        if snap.as_of > probe.CUTOFF and damage == "late-age":
            ref = replace(ref, freshness_s=1.301)
        return replace(snap, quality=(book, ref))

    monkeypatch.setattr(probe.SnapshotBuilder, "build", altered)
    code, report = probe.measured_replay(tmp_path)
    assert code == 2 and report["result"] is None
    assert report["error"] == {"type": "ValueError"}


def test_directory_alias_preserves_wal_checks_and_dangling_wal_blocks(tmp_path, pair, probe):
    folder = tmp_path / "originals"
    folder.mkdir()
    database, _ = (path.rename(folder / path.name) for path in pair)
    alias = tmp_path / "directory-alias"
    try:
        alias.symlink_to(folder, target_is_directory=True)
    except (NotImplementedError, PermissionError):
        pytest.skip("directory symlink creation unavailable")
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows requires permission to create symlinks")
        raise
    assert probe.verify(alias)["as_of"] == probe.CUTOFF.isoformat()
    wal = database.with_suffix(".duckdb.wal")
    wal.symlink_to(tmp_path / "unavailable-wal")
    with pytest.raises(ValueError, match="checkpoint"):
        probe.verify(alias)
    assert wal.is_symlink()


def test_replaced_archive_with_identical_size_and_mtime_is_not_verified(
    probe, tmp_path, pair, monkeypatch,
):
    import os

    database, _ = pair
    alternate = tmp_path / "replacement.duckdb"
    alternate.write_bytes(database.read_bytes())
    original = database.stat()
    os.utime(alternate, ns=(original.st_atime_ns, original.st_mtime_ns))
    copy = probe.shutil.copyfile

    def replace_during_copy(src, dst):
        copy(src, dst)
        os.replace(alternate, database)

    monkeypatch.setattr(probe.shutil, "copyfile", replace_during_copy)
    with pytest.raises(ValueError, match="changed during copy"):
        probe.verify(tmp_path)
