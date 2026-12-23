"""Rebuild the three closed #62 SPYBUSDT sessions offline. No network or stage approval."""

import argparse
import csv
import json
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
from zlib import error as DeflateError

import duckdb

from bstocks_alpha.data_plane import BOOK_SOURCE_ID, REFERENCE_SOURCE_ID, register_basis_csv
from quantos.data import (
    AnalyticalCatalog,
    SnapshotBuilder,
    SnapshotSourceQuery,
    assess_data_quality,
)
from quantos.time import as_utc


@dataclass(frozen=True)
class Batch:
    name: str
    csv_sha: str
    log_sha: str
    rows: int
    pings: int
    commit: str | None
    callbacks: bool


# Input pairs published in #62. Never use a digest from the package as authority.
BATCHES = (
    Batch(
        "2026-12-03-first",
        "120763cc91652cd6a4dcd229a6dc901be998cd2119f7bd1ac1abf0dca9ff41f8",
        "55ddefaef7e14c1e57f939a72820f7736bdf73ff26bdb8cd63870710c7e4df34",
        33,
        3,
        None,
        False,
    ),
    Batch(
        "2026-12-03-after-fix",
        "6fb558b3cb76f701414dae33c816c924d3eff7b8544e8432d10fb61a52cf56a3",
        "9a6a78fa6a2ca3366591510a16c539b04583327ac4afc9888b5c8da6a85e6f47",
        30,
        3,
        "ea7e166f555b5f7a0190ff005ab666edf733e16a",
        False,
    ),
    Batch(
        "2026-12-12",
        "fe183b27c133220e7d0c59bab66d9a0c2dfc8e714a40bbec5b149211bc9e220e",
        "08a11fad43250b7cadfba6722f302832b23d53bb34672ad9bc309020c6763623",
        20,
        2,
        "f7b43dde9be38fd2b59f19cbfa844870f4ce5903",
        True,
    ),
)
ARCHIVE_LIMIT = 128 * 1024
MEMBER_LIMIT = 64 * 1024
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
QUERIES = (
    SnapshotSourceQuery(
        BOOK_SOURCE_ID,
        "ts_event",
        "instrument_id",
        ("bid", "ask", "book_update_id", "book_age_ms", "capture_sequence", "ts_available"),
        "book.",
    ),
    SnapshotSourceQuery(
        REFERENCE_SOURCE_ID,
        "ts_event",
        "instrument_id",
        (
            "reference_price",
            "reference_lag_ms",
            "reference_receive_age_ms",
            "capture_sequence",
            "ts_available",
        ),
        "ref.",
    ),
)


class Mismatch(ValueError):
    """Only constant messages from this class may be included in diagnostics."""


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise Mismatch("duplicate field")
    return obj


def _read(path: Path):
    # Read only bounded data members. Do not extract files or execute bundled scripts.
    with path.open("rb") as source:
        raw = source.read(ARCHIVE_LIMIT + 1)
    if len(raw) > ARCHIVE_LIMIT:
        raise Mismatch("archive too large")
    with ZipFile(BytesIO(raw)) as archive:

        def member(name):
            if archive.namelist().count(name) != 1:
                raise Mismatch("missing or duplicate input")
            entry = archive.getinfo(name)
            if entry.compress_type not in (ZIP_DEFLATED, ZIP_STORED):
                raise Mismatch("unsupported compression")
            with archive.open(entry) as stream:
                data = stream.read(MEMBER_LIMIT + 1)
            if len(data) > MEMBER_LIMIT:
                raise Mismatch("member too large")
            return data

        quotes, log = member("observed.csv"), member("observed.log")
        identity = sha256(quotes).hexdigest(), sha256(log).hexdigest()
        batch = next((b for b in BATCHES if (b.csv_sha, b.log_sha) == identity), None)
        if batch is None:
            raise Mismatch("unrecognized input pair")
        return (
            batch,
            quotes,
            log.decode().splitlines(),
            json.loads(
                member("replay.json"),
                object_pairs_hook=_unique,
            ),
        )


def _instant(text: str) -> datetime:
    return as_utc(datetime.fromisoformat(text))


def _transport(batch, lines, times):
    events = [
        _unique([part.split("=", 1) for part in line.split()])
        for line in lines
        if line.startswith("ws_event=")
    ]
    names = ["connect_requested", "open", *(["ping"] * batch.pings), "cleanup_requested", "close"]
    if [e["ws_event"] for e in events] != names:
        raise Mismatch("unexpected connection lifecycle")
    socket = events[1]["connection_id"]
    if (
        not socket
        or socket == "-"
        or any(
            event["connection_id"] != ("-" if i in (0, len(events) - 2) else socket)
            for i, event in enumerate(events)
        )
    ):
        raise Mismatch("connection identity mismatch")
    stamps = [_instant(e["observed_at_utc"]) for e in events]
    discovery = "discovery_started observed_at_utc="
    if not lines[0].startswith(discovery) or _instant(lines[0][len(discovery) :]) > stamps[0]:
        raise Mismatch("discovery must precede connection request")
    if stamps != sorted(stamps) or not (stamps[1] <= times[0] <= times[-1] <= stamps[-2]):
        raise Mismatch("sample outside connection window")

    # Check log order, including the position of pings relative to CSV samples.
    timeline = []
    samples = 0
    for line in lines[1:]:
        if line.startswith("ws_event="):
            timeline.append(line.split()[0])
        elif line.startswith("ws_quality="):
            timeline.append("report")
        elif line.startswith("sample=1/1 "):
            timeline.append("sample")
            samples += 1
        elif line == "subscribed instruments=1 streams=2":
            timeline.append("subscribed")
        else:
            raise Mismatch("unexpected log entry")
    expected = ["ws_event=connect_requested", "ws_event=open", "subscribed"]
    reports = [
        json.loads(line.removeprefix("ws_quality="), object_pairs_hook=_unique)
        for line in lines
        if line.startswith("ws_quality=")
    ]
    if samples != batch.rows or len(reports) != (batch.rows if batch.callbacks else 0):
        raise Mismatch("sample or callback coverage mismatch")
    previous = stamps[1]
    for i, at in enumerate(times):
        if at <= previous:
            raise Mismatch("non-increasing sample time")
        expected.extend("ws_event=ping" for t in stamps[2:-2] if previous < t <= at)
        if batch.callbacks:
            if not previous < _instant(reports[i]["observed_at_utc"]) <= at:
                raise Mismatch("callback outside sample interval")
            if any(_instant(reports[i]["observed_at_utc"]) < t <= at for t in stamps[2:-2]):
                raise Mismatch("heartbeat and report order differ")
            expected.append("report")
        expected.append("sample")
        previous = at
    expected.extend("ws_event=ping" for t in stamps[2:-2] if t > previous)
    expected.extend(["ws_event=cleanup_requested", "ws_event=close"])
    if timeline != expected:
        raise Mismatch("transport and sample order differ")
    return events, reports


def _millis(instant):
    return (instant - EPOCH) // timedelta(milliseconds=1)


def _check_updates(rows, reports, times, opened):
    """Repeated keys must preserve the receipt clock, even when all prices are flat."""
    flat = {}
    for feed, key, age, fields in (
        ("book", "book_update_id", "book_age_ms", ("bid", "ask")),
        ("reference", "reference_timestamp_ms", "reference_receive_age_ms", ("reference_price",)),
    ):
        previous = None
        flat[feed] = 0
        for i, row in enumerate(rows):
            seq = int(row[key])
            sampled_ms = _millis(times[i])
            receipt = sampled_ms - int(row[age])
            if sampled_ms != int(row["observed_timestamp_ms"]) or int(row[age]) < 0:
                raise Mismatch("inconsistent sample clock")
            if previous is None or seq > previous[0]:
                # Receipts have millisecond precision. Both endpoints are inclusive.
                begin = times[i - 1] if i else opened
                end = _instant(reports[i]["observed_at_utc"]) if reports else times[i]
                if not _millis(begin) <= receipt <= _millis(end):
                    raise Mismatch("receipt outside update interval")
            prices = tuple(float(row[k]) for k in fields)
            if feed == "reference" and (
                seq > receipt or sampled_ms - seq != int(row["reference_lag_ms"])
            ):
                raise Mismatch("inconsistent reference clock")
            if previous is not None:
                old_key, old_receipt, old_prices = previous
                if (
                    seq < old_key
                    or receipt < old_receipt
                    or (seq == old_key and (receipt, prices) != (old_receipt, old_prices))
                ):
                    raise Mismatch("inconsistent feed update")
                if seq > old_key and prices == old_prices:
                    flat[feed] += 1
            if reports:
                # Only the Dec 12 session has counters. It reported no rejections.
                counts = reports[i][feed]
                if counts.keys() - {"accepted"} or any(
                    type(n) is not int or n <= 0 for n in counts.values()
                ):
                    raise Mismatch("unexpected callback counts")
                accepted = counts.get("accepted", 0)
                if (accepted > 0) != (previous is None or seq > previous[0]):
                    raise Mismatch("callback count and update disagree")
            previous = seq, receipt, prices
    return flat


def _replay(batch, quotes, rows, times, reports, root):
    capture = root / "observed.csv"
    capture.write_bytes(quotes)
    catalog = AnalyticalCatalog(root / "audit.duckdb")
    register_basis_csv(catalog, capture, output_dir=root / "parquet")
    registrations = catalog.registered_sources()
    for query in QUERIES:
        registered = registrations.get(query.source_id)
        if (
            registered is None
            or registered.source.expected_interval_s != 1.0
            or registered.source.metadata.get("capture_sha256") != batch.csv_sha
        ):
            raise Mismatch("source registration or expected interval changed")
    builder = SnapshotBuilder(catalog)
    source_ids = tuple(q.source_id for q in QUERIES)
    frames = []
    cutoffs = [times[0] - timedelta(microseconds=1), *times, times[-1] + timedelta(seconds=30)]
    for i, at in enumerate(cutoffs):
        snap = builder.build("SPYBUSDT.BINANCE", as_of=at, sources=QUERIES)
        if (
            snap.instrument_id != "SPYBUSDT.BINANCE"
            or snap.as_of != at
            or snap.source_ids != (source_ids if i else ())
            or tuple(q.source_id for q in snap.quality) != source_ids
            or any(q.as_of != at for q in snap.quality)
        ):
            raise Mismatch("unexpected instrument, cutoff or sources")
        frame = {
            "at": at.isoformat(),
            "health": [q.state.value for q in snap.quality],
            "age": [q.freshness_s for q in snap.quality],
        }
        frames.append(frame)
        if i == 0:
            empty = tuple(
                assess_data_quality(
                    registrations[key].source, as_of=at, last_event_at=None, observed_count=0
                )
                for key in source_ids
            )
            if snap.values or snap.quality != empty:
                raise Mismatch("unexpected data before first sample")
            continue

        seq = min(i, batch.rows)
        row = rows[seq - 1]
        sampled = times[seq - 1]
        book_age = int(row["book_age_ms"])
        lag = int(row["reference_lag_ms"])
        ref_age = int(row["reference_receive_age_ms"])
        ref_time = EPOCH + timedelta(milliseconds=int(row["reference_timestamp_ms"]))
        book_time = EPOCH + timedelta(milliseconds=int(row["observed_timestamp_ms"]) - book_age)
        expected = {
            "book.bid": float(row["bid"]),
            "book.ask": float(row["ask"]),
            "book.book_update_id": int(row["book_update_id"]),
            "book.book_age_ms": book_age,
            "book.capture_sequence": seq,
            "book.ts_available": sampled,
            "ref.reference_price": float(row["reference_price"]),
            "ref.reference_lag_ms": lag,
            "ref.reference_receive_age_ms": ref_age,
            "ref.capture_sequence": seq,
            "ref.ts_available": sampled,
        }
        # Reassess the CSV-derived clocks independently of the snapshot and saved manifest.
        quality = tuple(
            assess_data_quality(
                registrations[key].source, as_of=at, last_event_at=event, observed_count=1
            )
            for key, event in zip(source_ids, (book_time, ref_time), strict=True)
        )
        if (
            snap.values != expected
            or snap.quality != quality
            or any(type(snap.values[k]) is not int for k, v in expected.items() if type(v) is int)
        ):
            raise Mismatch("snapshot differs from sampled pair")
        frame.update(
            bid=snap.values["book.bid"],
            ask=snap.values["book.ask"],
            book_update_id=snap.values["book.book_update_id"],
            reference_price=snap.values["ref.reference_price"],
        )
        if i <= batch.rows and batch.commit:
            frame.update(
                bookAgeMs=book_age,
                referenceReceiveAgeMs=ref_age,
                referenceValidUtc=ref_time.isoformat(),
            )
        if i <= batch.rows and reports:
            frame["callbacks"] = reports[i - 1]
    if frames[0]["health"] != ["UNAVAILABLE"] * 2 or frames[-1]["health"] != ["STALE"] * 2:
        raise Mismatch("incorrect visibility or aging on fixed input")
    return frames


def verify(path: Path) -> dict:
    """Replay one pinned session. The returned counts exclude both artificial cutoffs."""
    batch, quotes, lines, saved = _read(path)
    rows = list(csv.DictReader(StringIO(quotes.decode())))
    if len(rows) != batch.rows or any(row["symbol"] != "SPYBUSDT" for row in rows):
        raise Mismatch("unexpected instrument or row count")
    times = [_instant(row["observed_at_utc"]) for row in rows]
    events, reports = _transport(batch, lines, times)
    flat = _check_updates(rows, reports, times, _instant(events[1]["observed_at_utc"]))
    with TemporaryDirectory() as tmp:
        frames = _replay(batch, quotes, rows, times, reports, Path(tmp))
    expected = {
        "symbol": "SPYBUSDT",
        "rows": batch.rows,
        "csvSha256": batch.csv_sha,
        "logSha256": batch.log_sha,
        "events": events,
        "frames": frames,
    }
    if batch.commit:
        expected.update(
            commit=batch.commit,
            uniqueBookIds=len({r["book_update_id"] for r in rows}),
            uniqueReferenceTimes=len({r["reference_timestamp_ms"] for r in rows}),
        )
    if reports:
        expected["quality"] = {
            feed: sum((Counter(r[feed]) for r in reports), Counter())
            for feed in ("book", "reference")
        }
    # Compare the reconstructed manifest, including field types. Never trust saved results.
    if json.dumps(saved, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise Mismatch("saved replay differs from reconstruction")
    return {
        "scope": "issue-62-offline-session-only",
        "batch": batch.name,
        "csv_sha256": batch.csv_sha,
        "log_sha256": batch.log_sha,
        "rows": batch.rows,
        "cutoffs": len(frames),
        "pings": batch.pings,
        "close_after_cleanup": True,
        "callbacks": expected.get("quality"),
        "unchanged_book_with_new_id": flat["book"],
        "unchanged_reference_with_new_time": flat["reference"],
        "observed_health": Counter("/".join(f["health"]) for f in frames[1:-1]),
        "before_first": frames[0]["health"],
        "fixed_input_after_30s": frames[-1]["health"],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args(argv)
    try:
        result = verify(args.archive)
    except Mismatch as exc:
        print(json.dumps({"error": str(exc)}))
        return 2
    except (
        OSError,
        duckdb.Error,
        BadZipFile,
        DeflateError,
        EOFError,
        RuntimeError,
        ValueError,
    ) as exc:
        print(json.dumps({"error": type(exc).__name__}))
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
