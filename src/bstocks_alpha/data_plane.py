"""Adapter from existing bStocks basis datasets into the generic QuantOs data plane."""

from __future__ import annotations

import argparse
from hashlib import file_digest
from pathlib import Path
from stat import S_ISREG
from tempfile import TemporaryDirectory

import duckdb

from quantos.data import AnalyticalCatalog, DataSource, Instrument, SnapshotSourceQuery

from .capture_time import ISO_CAPTURE_PATTERN, PAIRED_EXPECTED_INTERVAL_S, check_capture_header

BOOK_SOURCE_ID = "binance.bstocks.book"
REFERENCE_SOURCE_ID = "binance.bstocks.reference"
_DERIVED_COLUMNS = {
    "capture_sequence", "ts_observed_ms", "known_ms", "ts_capture",
    "instrument_id", "ts_book", "ts_reference", "ts_available",
}


def paired_basis_queries(
    *, include_book_update_id: bool = False,
) -> tuple[SnapshotSourceQuery, SnapshotSourceQuery]:
    """Project the two sides of a registered CSV, retaining each row's identity.

    REST captures can lack a book update ID. Require it only for captures that
    recorded one, since a SnapshotSourceQuery treats every named field as required.
    """
    prices = ("bid", "ask", "book_update_id") if include_book_update_id else ("bid", "ask")
    return (
        SnapshotSourceQuery(
            BOOK_SOURCE_ID, "ts_event", "instrument_id",
            (*prices, "book_age_ms", "capture_sequence", "ts_available"),
            prefix="book.",
        ),
        SnapshotSourceQuery(
            REFERENCE_SOURCE_ID, "ts_event", "instrument_id",
            ("reference_price", "reference_lag_ms", "reference_receive_age_ms",
             "capture_sequence", "ts_available"),
            prefix="ref.",
        ),
    )


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return file_digest(handle, "sha256").hexdigest()


def _capture_identity(path: Path) -> tuple[int, ...]:
    info = path.stat()
    if not S_ISREG(info.st_mode):
        raise ValueError("expected a regular CSV capture")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _publish_parquet(staged: Path, target: Path) -> tuple[Path, str]:
    """Publish without replacing an existing artifact, even on competing imports."""
    digest = _sha256(staged)
    published = target / f"{staged.stem}-{digest}.parquet"
    try:
        # Staging lives inside target. Link only complete files and let temporary
        # directory cleanup remove the staging name after both publications.
        published.hardlink_to(staged)
    except FileExistsError:
        if not S_ISREG(published.lstat().st_mode):
            raise ValueError(f"{published.name} is not a regular Parquet file") from None
        if _sha256(published) != digest:
            raise ValueError(f"Parquet SHA-256 mismatch: {published.name}") from None
    return published, digest


def register_basis_csv(
    catalog: AnalyticalCatalog,
    csv_path: str | Path,
    *,
    output_dir: str | Path = "data/catalog/bstocks",
) -> tuple[Path, Path]:
    """Split a paired capture into book and reference Parquet sources.

    Each symbol must be nonblank. Its exact text identifies both feeds.
    Epoch clocks and receipt ages must be nonnegative whole milliseconds
    in decimal notation (an all-zero fractional part is allowed). Invalid
    values abort both exports and leave any previously registered pair in place.
    A missing, malformed or contradictory derived lag hides that pair on both feeds.
    """
    # DuckDB expands globs even when a file with the literal name exists.
    source = Path(csv_path).absolute()
    if any(c in str(source) for c in "*?["):
        raise ValueError("expected one literal CSV path without glob characters")
    before = _capture_identity(source)
    capture_digest = _sha256(source)

    target = Path(output_dir)
    target.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target) as staging, duckdb.connect() as con:
        book_path = Path(staging) / "book.parquet"
        reference_path = Path(staging) / "reference.parquet"

        # Directory names like symbol=Y must not add or override fields in the hashed CSV.
        columns = con.read_csv(
            str(source), header=False, all_varchar=True, hive_partitioning=False,
        ).fetchone() or ()
        check_capture_header(columns)
        if "symbol" not in columns:
            raise ValueError("CSV capture requires a symbol column")
        # DuckDB matches identifiers without regard to ASCII case. A CSV field
        # carried through SELECT * can take precedence over our computed alias.
        conflicts = [c.strip() for c in columns if c.strip().lower() in _DERIVED_COLUMNS]
        if conflicts:
            raise ValueError(f"CSV capture contains derived columns: {conflicts}")
        # The original REST collector stamped the batch before fetching each
        # reference. Its precise availability cannot be recovered from the file.
        legacy_sample = "CASE WHEN book_update_id IS NOT NULL THEN observed_timestamp_ms END"
        # Inference can erase small fractions, and a direct BIGINT cast rounds them.
        # Validate original text before deriving event or availability timestamps.
        csv_types = {
            # Numeric or Boolean inference can collapse distinct instrument keys.
            "symbol": "VARCHAR",
            "book_update_id": "VARCHAR",
            "observed_timestamp_ms": "VARCHAR",
            "reference_timestamp_ms": "VARCHAR",
            "reference_lag_ms": "VARCHAR",
            "book_age_ms": "VARCHAR",
            "reference_receive_age_ms": "VARCHAR",
        }
        available_ms = legacy_sample
        if "available_timestamp_ms" in columns:
            csv_types["available_timestamp_ms"] = "VARCHAR"
            available_ms = f"""
                CASE WHEN available_timestamp_ms IS NULL THEN {legacy_sample}
                     ELSE whole_ms(available_timestamp_ms, 'available_timestamp_ms') END
            """
        con.execute(
            """
            CREATE TEMP MACRO parsed_ms(raw_ms) AS
                CASE WHEN regexp_full_match(trim(raw_ms), '[+]?[0-9]+([.]0+)?')
                     THEN TRY_CAST(trim(raw_ms) AS BIGINT) END;
            CREATE TEMP MACRO whole_ms(raw_ms, field_name) AS
                COALESCE(parsed_ms(raw_ms), error('invalid whole milliseconds in ' || field_name))
            """
        )
        capture_time = "ts_observed_ms"
        if "observed_at_utc" in columns:
            csv_types["observed_at_utc"] = "VARCHAR"
            capture_time = f"""
                CASE
                    WHEN NULLIF(trim(observed_at_utc, ' '), '') IS NULL THEN ts_observed_ms
                    WHEN regexp_full_match(trim(observed_at_utc, ' '), '{ISO_CAPTURE_PATTERN}')
                    THEN TRY_CAST(trim(observed_at_utc, ' ') AS TIMESTAMPTZ)
                END
            """
        con.execute(
            f"""
            CREATE TEMP TABLE basis AS
            WITH parsed AS (
                SELECT
                    * REPLACE (
                        CASE WHEN regexp_full_match(book_update_id, '[0-9]+')
                             THEN TRY_CAST(book_update_id AS BIGINT) END AS book_update_id,
                        whole_ms(observed_timestamp_ms, 'observed_timestamp_ms')
                            AS observed_timestamp_ms,
                        whole_ms(reference_timestamp_ms, 'reference_timestamp_ms')
                            AS reference_timestamp_ms,
                        parsed_ms(reference_lag_ms) AS reference_lag_ms,
                        whole_ms(book_age_ms, 'book_age_ms') AS book_age_ms,
                        whole_ms(reference_receive_age_ms, 'reference_receive_age_ms')
                            AS reference_receive_age_ms
                    ),
                    row_number() OVER () AS capture_sequence
                FROM read_csv_auto(?, header = true, types = ?, hive_partitioning = false)
            ), captures AS (
                SELECT
                    *,
                    make_timestamptz(observed_timestamp_ms * 1000) AS ts_observed_ms,
                    {available_ms} AS known_ms,
                    {capture_time} AS ts_capture
                FROM parsed
            )
            SELECT
                *,
                symbol || '.BINANCE' AS instrument_id,
                CASE WHEN book_age_ms <= observed_timestamp_ms
                     THEN make_timestamptz((observed_timestamp_ms - book_age_ms) * 1000)
                END AS ts_book,
                CASE
                    WHEN known_ms IS NOT NULL
                         AND date_trunc('milliseconds', ts_capture) = ts_observed_ms
                         -- Both sides depend on the same completed pair. Retain an
                         -- impossible reference receipt for audit without publishing it.
                         AND book_age_ms <= observed_timestamp_ms
                         AND reference_lag_ms = observed_timestamp_ms - reference_timestamp_ms
                         AND reference_receive_age_ms <= reference_lag_ms
                    THEN greatest(make_timestamptz(known_ms * 1000), ts_capture)
                END AS ts_available,
                make_timestamptz(reference_timestamp_ms * 1000) AS ts_reference
            FROM captures
            """,
            [str(source), csv_types],
        )
        # All subsequent exports use only the materialized table.
        if _capture_identity(source) != before:
            raise ValueError("CSV capture changed during import")
        instruments = con.execute(
            """
            SELECT DISTINCT
                instrument_id,
                symbol,
                base_asset,
                inferred_underlying_ticker
            FROM basis
            ORDER BY instrument_id
            """
        ).fetchall()
        if any(not isinstance(s, str) or not s.strip() for _, s, _, _ in instruments):
            raise ValueError("Every symbol must be nonblank")

        con.execute(
            """
            COPY (
                SELECT
                    instrument_id,
                    ts_book AS ts_event,
                    ts_available,
                    capture_sequence,
                    bid,
                    ask,
                    mid,
                    spread_bps,
                    book_age_ms,
                    book_update_id
                FROM basis
                ORDER BY ts_book, instrument_id, capture_sequence
            ) TO ? (FORMAT PARQUET)
            """,
            [str(book_path)],
        )
        con.execute(
            """
            COPY (
                SELECT
                    instrument_id,
                    ts_reference AS ts_event,
                    ts_available,
                    capture_sequence,
                    reference_price,
                    reference_lag_ms,
                    reference_receive_age_ms,
                    external_calculation_id
                FROM basis
                ORDER BY ts_reference, instrument_id, capture_sequence
            ) TO ? (FORMAT PARQUET)
            """,
            [str(reference_path)],
        )
        book_path, book_digest = _publish_parquet(book_path, target)
        reference_path, reference_digest = _publish_parquet(reference_path, target)

    with catalog.transaction() as connection:
        for instrument_id, symbol, base_asset, underlying in instruments:
            catalog.register_instrument(
                Instrument(
                    instrument_id=instrument_id,
                    symbol=symbol,
                    raw_symbol=symbol,
                    venue="BINANCE",
                    asset_class="TOKENIZED_EQUITY",
                    base_currency=base_asset,
                    quote_currency="USDT",
                    underlying_id=underlying,
                    metadata={"provider_domain": "bstocks"},
                ),
                connection=connection,
            )

        catalog.register_source(
            DataSource(
                source_id=BOOK_SOURCE_ID,
                provider="binance",
                dataset="bstocks_book",
                source_type="parquet",
                expected_interval_s=PAIRED_EXPECTED_INTERVAL_S,
                description="Best bid/ask observations extracted from paired bStocks collection.",
                metadata={
                    "availability_column": "ts_available",
                    "sequence_column": "capture_sequence",
                    "capture_sha256": capture_digest,
                    "parquet_sha256": book_digest,
                },
            ),
            parquet_path=book_path.resolve(),
            connection=connection,
        )
        catalog.register_source(
            DataSource(
                source_id=REFERENCE_SOURCE_ID,
                provider="binance",
                dataset="bstocks_reference_price",
                source_type="parquet",
                expected_interval_s=PAIRED_EXPECTED_INTERVAL_S,
                description="Reference-price observations extracted from paired bStocks collection.",
                metadata={
                    "availability_column": "ts_available",
                    "sequence_column": "capture_sequence",
                    "capture_sha256": capture_digest,
                    "parquet_sha256": reference_digest,
                },
            ),
            parquet_path=reference_path.resolve(),
            connection=connection,
        )
    return book_path, reference_path


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Register an existing bStocks basis CSV in the QuantOs analytical catalog"
    )
    parser.add_argument("--input", default="data/stream_basis.csv")
    parser.add_argument("--catalog", default="data/quantos.duckdb")
    parser.add_argument("--output-dir", default="data/catalog/bstocks")
    return parser


def main() -> None:
    args = _parser().parse_args()
    catalog = AnalyticalCatalog(args.catalog)
    book_path, reference_path = register_basis_csv(
        catalog,
        args.input,
        output_dir=args.output_dir,
    )
    print(f"registered {BOOK_SOURCE_ID}: {book_path}")
    print(f"registered {REFERENCE_SOURCE_ID}: {reference_path}")
    print(f"instruments={len(catalog.list_instruments())}")


if __name__ == "__main__":
    main()
