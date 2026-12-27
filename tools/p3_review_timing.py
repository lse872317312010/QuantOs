"""Measure historical SPYBUSDT pair freshness, without reviewing or registering forecasts."""

import argparse
import csv
import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
from io import StringIO
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory

import duckdb
from review_inputs import read_regular

from bstocks_alpha.capture_time import check_capture_header
from bstocks_alpha.data_plane import paired_basis_queries, register_basis_csv
from bstocks_alpha.evidence import BStocksBasisEvidenceProvider
from bstocks_alpha.features.basis import quote_basis
from quantos.data import AnalyticalCatalog, DataQualityState, SnapshotBuilder, assess_data_quality
from quantos.time import DEFAULT_STALE_AFTER_INTERVALS, as_utc

INSTRUMENT = "SPYBUSDT.BINANCE"
QUERIES = paired_basis_queries()
PROVIDER = BStocksBasisEvidenceProvider(require_paired_capture=True)
US = timedelta(microseconds=1)
MAX_BYTES = 128 * 1024
MAX_ROWS = 512


def _healthy_through(quality, sources):
    """Check the proposed endpoint against the actual policy on this fixed pair."""
    clocks = [(sources[q.source_id], q.last_event_at) for q in quality]
    end = min(
        event + timedelta(seconds=source.expected_interval_s * DEFAULT_STALE_AFTER_INTERVALS)
        for source, event in clocks
    )

    def states(at):
        return {
            assess_data_quality(
                source, as_of=at, last_event_at=event, observed_count=1
            ).state
            for source, event in clocks
        }

    if states(end) != {DataQualityState.HEALTHY} or DataQualityState.STALE not in states(end + US):
        raise ValueError("cannot verify the quality boundary")
    return end


def _prices(values):
    # Even a hidden or superseded row must contain valid quotes. Only accept
    # decimal prices that survive the capture adapter's float round trip.
    quote = quote_basis(*values)
    prices = quote.bid, quote.ask, quote.reference
    if any(Decimal(text) != Decimal(str(price)) for text, price in zip(values, prices, strict=True)):
        raise ValueError("price precision lost")
    return prices


def _sample(builder, sources, sequence, at, prices):
    row = {
        "capture_sequence": sequence,
        "available_at": at.isoformat() if at else None,
        "status": "UNPAIRED",
        "health": None,
        "healthy_through": None,
        "freshness_us": None,
        "review_upper_bound_us": None,
    }
    if at is None:
        return row
    snap = builder.build(INSTRUMENT, as_of=at, sources=QUERIES)
    if any(q.state not in (DataQualityState.HEALTHY, DataQualityState.STALE) for q in snap.quality):
        raise ValueError("cannot assess both sources")
    # A late or superseded row can expose two different captures or a previous valid pair.
    if any(snap.values.get(q.value_key("capture_sequence")) != sequence for q in QUERIES):
        return row
    fields = ("book.bid", "book.ask", "ref.reference_price")
    if tuple(float(snap.values[key]) for key in fields) != prices:
        raise ValueError("price changed during import")
    (evidence,) = PROVIDER.collect_evidence(
        instrument=INSTRUMENT, as_of=at, context={"snapshot": snap}
    )
    if evidence.metadata["capture_available_at"] != at.isoformat():
        raise ValueError("unexpected pair availability")
    row["health"] = [q.state.value for q in snap.quality]
    if DataQualityState.STALE in row["health"]:
        row["status"] = "STALE"
        return row
    end = _healthy_through(snap.quality, sources)
    row["healthy_through"] = end.isoformat()
    row["freshness_us"] = (end - at) // US
    # A binary midpoint can differ from the exact reference by one ulp.
    bid, ask, reference = (Fraction(str(value)) for value in prices)
    if bid + ask == 2 * reference:
        row["status"] = "ZERO_BASIS"
    elif evidence.metadata["basis_bps"] == 0:
        raise ValueError("nonzero basis lost during calculation")
    else:
        row["status"] = "AT_BOUNDARY" if end == at else "TIME_REMAINING"
        row["review_upper_bound_us"] = row["freshness_us"]
    return row


def _summary(samples, key):
    limits = [row[key] for row in samples if row[key] is not None]
    return {
        "count": len(limits),
        "min_us": min(limits, default=None),
        "median_us": median(limits) if limits else None,
        "max_us": max(limits, default=None),
        "lt_1s": sum(v < 1_000_000 for v in limits),
        "lt_2s": sum(v < 2_000_000 for v in limits),
    }


def measure(path: Path) -> dict:
    """Inspect one closed CSV batch. Never open a user catalog or forecast journal."""
    raw = read_regular(path, MAX_BYTES)
    records = csv.reader(StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    header = next(records, [])
    check_capture_header(header)
    indexes = [header.index(key) for key in ("bid", "ask", "reference_price")]
    prices = []
    count = 0
    for count, record in enumerate(records, 1):
        if count > MAX_ROWS or len(record) != len(header) or len(header) > 32:
            raise ValueError("invalid batch size or CSV shape")
        prices.append(_prices([record[i] for i in indexes]))
    if not count:
        raise ValueError("empty capture")

    digest = sha256(raw).hexdigest()
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        capture = root / "capture.csv"
        capture.write_bytes(raw)
        catalog = AnalyticalCatalog(root / "catalog.duckdb")
        book, _ = register_basis_csv(catalog, capture, output_dir=root / "parquet")
        sources = {s.source_id: s for s in catalog.list_sources()}
        if any(s.metadata["capture_sha256"] != digest for s in sources.values()):
            raise ValueError("unexpected capture version")
        builder = SnapshotBuilder(catalog)
        with catalog.connection() as con:
            # Use the importer's availability, including a null for an unpublished row.
            clocks = con.execute(
                "SELECT capture_sequence, ts_available "
                "FROM read_parquet(?, hive_partitioning=false) "
                "WHERE instrument_id = ? ORDER BY capture_sequence",
                [str(book), INSTRUMENT],
            ).fetchall()
            if len(clocks) != count:
                raise ValueError("expected a single SPYBUSDT batch")
            now = datetime.now(UTC)
            samples = []
            for i, (sequence, at) in enumerate(clocks, 1):
                if sequence != i:
                    raise ValueError("unexpected capture order")
                if at is not None:
                    at = as_utc(at)
                    if at > now:
                        raise ValueError("capture not yet available")
                samples.append(_sample(builder, sources, sequence, at, prices[i - 1]))

    return {
        "scope": "historical_freshness_only",
        "instrument": INSTRUMENT,
        "csv_sha256": digest,
        "rows": count,
        "statuses": Counter(s["status"] for s in samples),
        "healthy_pairs": _summary(samples, "freshness_us"),
        "healthy_nonzero_pairs": _summary(samples, "review_upper_bound_us"),
        "samples": samples,
    }


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "expected one local capture CSV\n")


def main(argv=None) -> int:
    parser = _Parser(description=__doc__)
    parser.add_argument("capture", type=Path)
    args = parser.parse_args(argv)
    try:
        result = measure(args.capture)
    except (OSError, csv.Error, duckdb.Error, TypeError, ValueError, ArithmeticError, KeyError) as exc:
        print(json.dumps({"error": type(exc).__name__}))
        return 1
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
