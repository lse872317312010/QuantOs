"""Offline consistency check for the specific #23/#56 pair, never a stage approval."""

import argparse
import csv
import json
import re
import shutil
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from io import StringIO
from pathlib import Path
from platform import python_version
from stat import S_ISREG
from tempfile import TemporaryDirectory
from time import perf_counter_ns, process_time_ns

import duckdb
from probe_p2_graphiti import BODY_SHA, PUBLISHED, TICK, URI

from bstocks_alpha.capture_time import ISO_CAPTURE_PATTERN
from bstocks_alpha.data_plane import (
    BOOK_SOURCE_ID,
    REFERENCE_SOURCE_ID,
    paired_basis_queries,
    register_basis_csv,
)
from quantos.contracts import EvidenceDomain
from quantos.data import (
    AnalyticalCatalog,
    DataQualityReport,
    DataQualityState,
    SnapshotBuilder,
    assess_data_quality,
)
from quantos.data.catalog import SourceAvailabilityError
from quantos.data.fomc import FomcArchive, StatementVersion
from quantos.evidence.fomc import FomcStatementEvidenceProvider
from quantos.learning import EvidenceLink, EvidenceRole, KnowledgeKind

# Original response and zero-based, half-open byte range from p1-fomc-provenance.md.
PAGE_SHA = "59c21dc7b8ee70bfdd9ef9de8a15b540fa7401bfd9a4379758f9926f3dc7ca1b"
PAGE_SIZE = 83_055
BODY_START, BODY_END = 71_540, 72_722
CSV_SHA = "d1544d946fe1c173daa72be4017b6e816cb914c8b24da1d5c22fe31aa142ca58"
CSV_SIZE = 576
SEEN = datetime.fromisoformat("2026-11-30T02:36:09.263470Z")
RECORDED = datetime.fromisoformat("2026-11-30T02:46:00.268472Z")
CAPTURE = datetime.fromisoformat("2026-11-30T06:46:08.774783Z")
CUTOFF = datetime.fromisoformat("2026-11-30T06:46:08.775Z")
CITATIONS = {
    1: "cf471d26fc1bca00df5b51c0c52f594d4d08c946307349a68837d3a231db2b8c",
    2: "a5464a08efbd328c1577c930bdf146201d4220dc35da083b338e350884a74a9e",
    5: "fd2b7d338180fc02a18c2d0144ffcc132b981944e08dfa609eeef5ecad33d866",
}
# UTF-8 digests of the three normalized paragraphs in the existing P1 review copy.
# Citation IDs alone cannot detect changed extraction under an unchanged version tag.
PARAGRAPH_SHA = {
    1: "99242f3967b5219094d6b337ff9b752113a920b4362f19d71c5dd85608829b18",
    2: "2158ec42ca724b62b84fe7b2c560420a1895f0f22577cc63457571df0aef04b1",
    5: "7ed589c304d5cbde26cd20f77762f3b5c4352099352e248360821202155813b0",
}
EXPECTED = {"bid": 734.89, "ask": 734.92, "reference_price": 735.04}
QUERIES = paired_basis_queries()


class PageMismatch(ValueError):
    """The local audit copy cannot establish the documented body location."""


def _check_page(path: Path, version: StatementVersion) -> dict:
    # Use one bounded binary read. Never render the page, follow links or copy it to disk.
    with path.open("rb") as stream:
        data = stream.read(PAGE_SIZE + 1)
    if len(data) != PAGE_SIZE or sha256(data).hexdigest() != PAGE_SHA:
        raise PageMismatch("unexpected statement.html size or SHA-256")
    if data[BODY_START:BODY_END] != version.raw_body:
        raise PageMismatch("statement.html byte range differs from the archived statement")
    return {
        "sha256": PAGE_SHA,
        "size_bytes": PAGE_SIZE,
        "body_start": BODY_START,
        "body_end_exclusive": BODY_END,
        "attribution": version.attribution,
        "license_uri": version.license_uri,
    }


def _check_paragraphs(
    archive: FomcArchive, version: StatementVersion, cutoff: datetime,
) -> dict[int, str]:
    """Compare the active review evidence with the archive and the pinned P1 text."""
    digests = {}
    for number in (1, 2, 5):
        provider = FomcStatementEvidenceProvider(archive, URI, number)
        link = provider.evidence_link(cutoff)
        text = version.paragraph(number)
        digest = sha256(text.encode("utf-8")).hexdigest()
        expected = EvidenceLink(
            evidence_id=CITATIONS[number],
            source_uri=version.canonical_uri,
            source_family=version.source_family,
            content_sha256=version.version_id,
            published_at=version.published_at,
            first_seen_at=version.first_seen_at,
            recorded_at=version.recorded_at,
            kind=KnowledgeKind.OBSERVATION,
            role=EvidenceRole.CONTEXT,
        )
        if digest != PARAGRAPH_SHA[number] or link != expected:
            raise ValueError(f"citation or text mismatch at paragraph {number}")

        rows = provider.collect_evidence(instrument="FOMC", as_of=cutoff, context={})
        if len(rows) != 1:
            raise ValueError(f"expected one observation at paragraph {number}")
        row = rows[0]
        metadata = {
            "evidence_id": link.evidence_id,
            "canonical_uri": link.source_uri,
            "source_family": link.source_family,
            "version_id": link.content_sha256,
            "paragraph_number": number,
            "extraction_version": version.extraction_version,
            "published_at": link.published_at.isoformat(),
            "first_seen_at": link.first_seen_at.isoformat(),
            "recorded_at": link.recorded_at.isoformat(),
            "available_at": link.available_at.isoformat(),
            "kind": link.kind.value,
            "role": link.role.value,
        }
        if (
            row.summary != text
            or row.domain != EvidenceDomain.EVENT
            or row.directional_score != 0
            or row.source != link.source_family
            or row.observed_at != link.published_at
            or row.available_at != link.available_at
            or any(row.metadata.get(k) != v for k, v in metadata.items())
        ):
            raise ValueError(f"review evidence mismatch at paragraph {number}")
        digests[number] = digest
    return digests


def _statement(archive: FomcArchive, page: Path | None = None) -> dict:
    try:
        archive.as_of(URI, RECORDED - TICK)
    except SourceAvailabilityError as error:
        if not str(error).startswith("no matching FOMC statement version"):
            raise
    else:
        raise ValueError("statement visible before recording")

    version = archive.as_of(URI, CUTOFF)
    if (
        version.version_id != BODY_SHA
        or version.revision != 1
        or version.supersedes_version_id is not None
        or version.published_at != PUBLISHED
        or version.first_seen_at != SEEN
        or version.recorded_at != RECORDED
        or version.available_at != RECORDED
        or archive.as_of(URI, RECORDED) != version
    ):
        raise ValueError("unexpected active statement or clock")
    statement = {
        "uri": URI,
        "version": version.version_id,
        "published_at": version.published_at.isoformat(),
        "first_seen_at": version.first_seen_at.isoformat(),
        "recorded_at": version.recorded_at.isoformat(),
        "available_at": version.available_at.isoformat(),
        "extraction": version.extraction_version,
        "paragraph_ids": CITATIONS,
        "paragraph_sha256": _check_paragraphs(archive, version, CUTOFF),
    }
    if page is not None:
        statement["source_page"] = _check_page(page, version)
    return statement


def _market(catalog: AnalyticalCatalog, capture: bytes) -> dict:
    registrations = catalog.registered_sources()
    source_ids = (BOOK_SOURCE_ID, REFERENCE_SOURCE_ID)
    for key in source_ids:
        entry = registrations.get(key)
        if entry is None or entry.source.metadata.get("capture_sha256") != CSV_SHA:
            raise ValueError(f"unexpected capture SHA-256 for {key}")
        if entry.source.expected_interval_s != 1.0:
            raise ValueError(f"unexpected source interval for {key}")
    builder = SnapshotBuilder(catalog)
    # Event clocks use whole milliseconds. Availability keeps the exact capture instant.
    ms = timedelta(milliseconds=1)
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    observed = (CAPTURE - epoch) // ms
    book_age, ref_age, ref_lag = 150, 0, 1300
    book_event = epoch + (observed - book_age) * ms
    ref_event = epoch + (observed - ref_lag) * ms

    def snapshot(at):
        result = builder.build("SPYBUSDT.BINANCE", as_of=at, sources=QUERIES)
        if result.instrument_id != "SPYBUSDT.BINANCE" or result.as_of != at:
            raise ValueError("unexpected snapshot instrument or cutoff")
        if at < CAPTURE:
            empty = tuple(
                DataQualityReport.unavailable(key, at, "no observations") for key in source_ids
            )
            if result.source_ids or result.values or result.quality != empty:
                raise ValueError("expected no observations before capture")
            return result
        if result.source_ids != source_ids:
            raise ValueError("pair unavailable, unhealthy or different")
        values = result.values
        book = values.get("book.capture_sequence")
        ref = values.get("ref.capture_sequence")
        if type(book) is not int or type(ref) is not int or book < 1 or book != ref:
            raise ValueError("unexpected paired capture sequence")
        ages = (
            values.get("book.book_age_ms"),
            values.get("ref.reference_receive_age_ms"),
            values.get("ref.reference_lag_ms"),
        )
        quality = tuple(
            assess_data_quality(
                registrations[key].source, as_of=at, last_event_at=event, observed_count=1
            )
            for key, event in zip(source_ids, (book_event, ref_event), strict=True)
        )
        if (
            result.quality != quality
            or ages != (book_age, ref_age, ref_lag)
            or any(type(age) is not int for age in ages)
        ):
            raise ValueError("unexpected event clocks")
        return result

    snapshot(CAPTURE - TICK)
    captured = snapshot(CAPTURE)
    pair = snapshot(CUTOFF)
    if any(
        q.state != DataQualityState.HEALTHY for view in (captured, pair) for q in view.quality
    ) or captured.values != pair.values:
        raise ValueError("pair unavailable, unhealthy or different")

    # The latest event can come from a different CSV row on each side.
    # Read the provenance alongside the prices in the same snapshot projections.
    data = pair.values
    prices = {
        "bid": data.get("book.bid"),
        "ask": data.get("book.ask"),
        "reference_price": data.get("ref.reference_price"),
    }
    if prices != EXPECTED:
        raise ValueError("pair unavailable, unhealthy or different")
    if (
        data.get("book.ts_available") != CAPTURE
        or data.get("ref.ts_available") != CAPTURE
        or tuple(q.freshness_s for q in pair.quality) != (0.151, 1.301)
    ):
        raise ValueError("unexpected event clocks")
    # Both projections can carry the same wrong sequence. Check the original records
    # and use the last matching sequence to break ties at identical event clocks.
    clocks = {
        "observed_timestamp_ms": observed,
        "available_timestamp_ms": observed,
        "reference_timestamp_ms": observed - ref_lag,
        "book_age_ms": book_age,
        "reference_receive_age_ms": ref_age,
        "reference_lag_ms": ref_lag,
    }
    sequence = data["book.capture_sequence"]
    selected = None
    for number, row in enumerate(csv.DictReader(StringIO(capture.decode())), 1):
        # fromisoformat would truncate a later sub-microsecond sample to CAPTURE.
        stamp = (row.get("observed_at_utc") or "").strip(" ")
        if row.get("symbol") != "SPYBUSDT" or not re.fullmatch(ISO_CAPTURE_PATTERN, stamp):
            continue
        try:
            sampled = datetime.fromisoformat(stamp)
        except ValueError:
            continue
        if sampled == CAPTURE and all(
            re.fullmatch(rf"[+]?0*{value}([.]0+)?", (row.get(key) or "").strip(" "))
            for key, value in clocks.items()
        ):
            selected = number, row
    if not selected or selected[0] != sequence or any(
        float(selected[1].get(key) or "") != value for key, value in prices.items()
    ):
        raise ValueError("unexpected paired capture sequence or source row")
    late = snapshot(CUTOFF + timedelta(seconds=30))
    if late.values != data or any(q.state != DataQualityState.STALE for q in late.quality):
        raise ValueError("expected stale quotes on fixed input")
    return {
        "csv_sha256": CSV_SHA,
        "capture": CAPTURE.isoformat(),
        "capture_sequence": sequence,
        "book_age_ms": data["book.book_age_ms"],
        "reference_receive_age_ms": data["ref.reference_receive_age_ms"],
        "reference_lag_ms": data["ref.reference_lag_ms"],
        "values": prices,
        "freshness_s": {q.source_id: q.freshness_s for q in pair.quality},
        "fixed_input_after_30s": [q.state for q in late.quality],
    }


class MissingOriginals(ValueError):
    def __init__(self, names: list[str]):
        self.names = names
        super().__init__("missing originals: " + ", ".join(names))


def _archive_identity(database: Path) -> tuple[int, ...]:
    # DuckDB's recovery log is named after the database path. A second name can
    # expose the old database image without the WAL beside the writer's name.
    info = database.lstat()
    if not S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("use the original regular statement database without file links")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _wal_present(wal: Path) -> bool:
    try:
        wal.lstat()  # A dangling link is also a directory entry requiring investigation.
    except FileNotFoundError:
        return False
    return True


def verify(folder: Path, *, check_page: bool = False) -> dict:
    """Use only the trusted, closed original archive and the exact pinned CSV."""
    database = folder / "statements.duckdb"
    source = folder / "live_snapshot.csv"
    page = folder / "statement.html" if check_page else None
    missing = [p.name for p in (database, source, page) if p is not None and not p.is_file()]
    if missing:
        raise MissingOriginals(missing)
    with source.open("rb") as stream:
        data = stream.read(CSV_SIZE + 1)
    if len(data) != CSV_SIZE or sha256(data).hexdigest() != CSV_SHA:
        raise ValueError("unexpected live_snapshot.csv size or SHA-256")

    # Catalog construction can issue DDL. Never open the original database for writing.
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        copy = root / "statements.duckdb"
        wal = database.with_suffix(".duckdb.wal")
        before = _archive_identity(database)
        if _wal_present(wal):
            raise ValueError("close and checkpoint the statement archive first")
        shutil.copyfile(database, copy)
        if _wal_present(wal) or _archive_identity(database) != before:
            raise ValueError("statement archive changed during copy")
        statement = _statement(FomcArchive(AnalyticalCatalog(copy)), page)
        capture = root / "capture.csv"
        capture.write_bytes(data)
        catalog = AnalyticalCatalog(root / "market.duckdb")
        paths = register_basis_csv(catalog, capture, output_dir=root / "parquet")
        market = _market(catalog, data)
    return {
        "scope": "issue-23-same-cutoff-only",
        "duckdb_version": duckdb.__version__,
        "rebuilt_parquet": [path.name for path in paths],
        "as_of": CUTOFF.isoformat(),
        "statement": statement,
        "market": market,
    }


def measured_replay(folder: Path, *, check_page: bool = False) -> tuple[int, dict]:
    """Measure one offline attempt, including failed checks and temporary cleanup."""
    wall_start = perf_counter_ns()
    cpu_start = process_time_ns()
    try:
        result = verify(folder, check_page=check_page)
    except (ValueError, OSError, duckdb.Error) as exc:
        # Only expose fixed input names and the error class in shareable diagnostics.
        error = {"type": type(exc).__name__}
        if isinstance(exc, MissingOriginals):
            error["missing"] = exc.names
        result = None
        code = 2 if isinstance(exc, ValueError) else 1
    else:
        error = None
        code = 0
    cpu_ns = process_time_ns() - cpu_start
    elapsed_ns = perf_counter_ns() - wall_start
    return code, {
        "scope": "issue-23-offline-attempt",
        "python_version": python_version(),
        "duckdb_version": duckdb.__version__,
        "exit_code": code,
        "elapsed_ns": elapsed_ns,
        "process_cpu_ns": cpu_ns,
        "unmeasured": ["original_capture", "network", "human_review", "monetary_cost"],
        "error": error,
        "result": result,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument(
        "--report", action="store_true",
        help="emit JSON with offline wall and CPU times even for failed checks",
    )
    parser.add_argument(
        "--check-page", action="store_true",
        help="also compare the original local statement.html byte range with the archive",
    )
    args = parser.parse_args(argv)
    if args.report:
        code, report = measured_replay(args.folder, check_page=args.check_page)
        print(json.dumps(report, indent=2))
        return code
    try:
        print(json.dumps(verify(args.folder, check_page=args.check_page), indent=2))
    except ValueError as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
