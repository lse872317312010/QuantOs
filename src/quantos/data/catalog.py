"""DuckDB-backed local analytical catalog for source, instrument and Parquet metadata."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import file_digest
from pathlib import Path
from stat import S_ISREG
from typing import Any

import duckdb

from .models import DataSource, Instrument

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class SourceAvailabilityError(ValueError):
    """The source cannot supply a verifiable point-in-time result."""


@contextmanager
def _parquet_read(source_id: str, operation: str) -> Iterator[None]:
    """Isolate input failures without hiding query errors or engine interruptions."""
    try:
        yield
    except duckdb.Error as exc:
        # DuckDB 1.5.6 exposes some Parquet metadata/page decoding failures
        # as a plain Error, not an IOException or InvalidInputException.
        protocol_error = type(exc) is duckdb.Error and str(exc).startswith("TProtocolException:")
        if not protocol_error and not isinstance(
            exc, (duckdb.IOException, duckdb.InvalidInputException, duckdb.SerializationException)
        ):
            raise
        raise SourceAvailabilityError(
            f"{source_id} cannot {operation} its Parquet dataset"
        ) from exc


@dataclass(frozen=True, slots=True)
class RegisteredSource:
    source: DataSource
    parquet_path: str | None


def _relative_parquet(path: str) -> bool:
    return not Path(path).is_absolute() and not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", path)


def _registration_path(path: str | Path | None) -> str | None:
    if path is None:
        return None
    text = str(path)
    if not _relative_parquet(text):
        return text
    # DuckDB interprets a leading ~/ but not ./~/. Preserve user-supplied
    # globs and .. components, including those following a directory symlink.
    home = text.startswith("~/")
    if text.startswith("~") and not home:
        raise SourceAvailabilityError("ambiguous home-relative Parquet path")
    base = Path.home() if home else Path.cwd()
    if not text or Path(text).anchor or any(c in str(base) for c in "*?["):
        raise SourceAvailabilityError("cannot safely anchor relative Parquet path")
    return str(base / (text[2:].lstrip("/") if home else text))


def _pinned_file(source: DataSource, path: str | Path | None) -> tuple[Path, str] | None:
    if "parquet_sha256" not in source.metadata:
        return None
    expected = source.metadata["parquet_sha256"]
    if not isinstance(expected, str) or not re.fullmatch("[0-9a-f]{64}", expected):
        raise SourceAvailabilityError(f"{source.source_id} has an invalid Parquet SHA-256")
    # DuckDB can expand a literal directory like data[1] to a different file.
    if path is None or not Path(path).is_absolute() or any(c in str(path) for c in "*?["):
        raise SourceAvailabilityError(f"{source.source_id} needs one literal absolute Parquet path")
    return Path(path), expected


@contextmanager
def _verified_parquet(registration: RegisteredSource) -> Iterator[None]:
    """Check a pinned local file before reading and detect replacement during the query."""
    pin = _pinned_file(registration.source, registration.parquet_path)
    if pin is None:
        yield
        return
    path, expected = pin
    source_id = registration.source.source_id

    def identity() -> tuple[int, ...]:
        try:
            info = path.lstat()
        except OSError as exc:
            raise SourceAvailabilityError(f"{source_id} cannot inspect its Parquet file") from exc
        if not S_ISREG(info.st_mode):
            raise SourceAvailabilityError(f"{source_id} needs a regular Parquet file")
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    before = identity()
    try:
        with path.open("rb") as stream:
            actual = file_digest(stream, "sha256").hexdigest()
    except OSError as exc:
        raise SourceAvailabilityError(f"{source_id} cannot verify its Parquet file") from exc
    if actual != expected:
        raise SourceAvailabilityError(f"{source_id} Parquet SHA-256 mismatch")
    yield
    if identity() != before:
        raise SourceAvailabilityError(f"{source_id} Parquet file changed during read")


class AnalyticalCatalog:
    """Small local catalog; DuckDB supplies the query/storage engine."""

    def __init__(
        self, path: str | Path = "data/quantos.duckdb", *, read_only: bool = False,
    ) -> None:
        self._read_only = read_only
        self.path = str(path)
        self._file: tuple[Path, Path, os.stat_result] | None = None
        if read_only:
            if not Path(self.path).is_file():
                raise SourceAvailabilityError("expected an existing local catalog file")
        elif self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as con:
            if not read_only:
                self._ensure_schema(con)
            # Bind to the file DuckDB opened, leaving its in-memory names intact.
            (filename,) = con.execute(
                "SELECT path FROM system.main.duckdb_databases() "
                "WHERE database_name = current_database()"
            ).fetchone()
            if filename is not None:
                # DuckDB 1.4 can name the write-ahead log after a file symlink.
                # Keep its last component, while binding the parent and target.
                opened = Path(filename)
                entry = opened.parent.resolve(strict=True) / opened.name
                self._file = entry, entry.resolve(strict=True), entry.stat()
                self.path = str(entry)

    def _check_file(self) -> None:
        # A catalog grows and checkpoints. Pin its identity, not its size or mtime.
        if self._file is None:
            return
        entry, target, identity = self._file
        try:
            if (
                self.path == str(entry)
                and entry.resolve(strict=True) == target
                and os.path.samestat(identity, entry.stat())
            ):
                return
        except (OSError, RuntimeError) as exc:
            raise SourceAvailabilityError("cannot locate original catalog file") from exc
        raise SourceAvailabilityError("catalog file was redirected or replaced")

    @contextmanager
    def connection(
        self, existing: duckdb.DuckDBPyConnection | None = None,
    ) -> Iterator[duckdb.DuckDBPyConnection]:
        if existing is not None:
            yield existing
            return
        # Reopening a missing database would silently create a new one.
        self._check_file()
        con = duckdb.connect(self.path, read_only=self._read_only)
        try:
            con.execute("SET TimeZone = 'UTC'")
            yield con
        finally:
            con.close()

    @contextmanager
    def transaction(self) -> Iterator[duckdb.DuckDBPyConnection]:
        """Close without committing if any registration fails."""
        with self.connection() as con:
            con.begin()
            yield con
            con.commit()

    @staticmethod
    def _ensure_schema(con: duckdb.DuckDBPyConnection) -> None:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS quantos_sources (
                source_id VARCHAR PRIMARY KEY,
                provider VARCHAR NOT NULL,
                dataset VARCHAR NOT NULL,
                source_type VARCHAR NOT NULL,
                expected_interval_s DOUBLE,
                description VARCHAR NOT NULL,
                metadata_json VARCHAR NOT NULL,
                parquet_path VARCHAR
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS quantos_instruments (
                instrument_id VARCHAR PRIMARY KEY,
                symbol VARCHAR NOT NULL,
                venue VARCHAR NOT NULL,
                asset_class VARCHAR NOT NULL,
                quote_currency VARCHAR,
                base_currency VARCHAR,
                underlying_id VARCHAR,
                raw_symbol VARCHAR,
                metadata_json VARCHAR NOT NULL
            )
            """
        )

    def register_source(
        self, source: DataSource, *, parquet_path: str | Path | None = None,
        connection: duckdb.DuckDBPyConnection | None = None,
    ) -> None:
        # A digest still requires a literal absolute path from the caller.
        _pinned_file(source, parquet_path)
        dataset = _registration_path(parquet_path)
        with self.connection(connection) as con:
            con.execute(
                """
                INSERT OR REPLACE INTO quantos_sources VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    source.source_id,
                    source.provider,
                    source.dataset,
                    source.source_type,
                    source.expected_interval_s,
                    source.description,
                    json.dumps(source.metadata, sort_keys=True),
                    dataset,
                ],
            )

    def register_instrument(
        self, instrument: Instrument, *, connection: duckdb.DuckDBPyConnection | None = None,
    ) -> None:
        with self.connection(connection) as con:
            con.execute(
                """
                INSERT OR REPLACE INTO quantos_instruments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    instrument.instrument_id,
                    instrument.symbol,
                    instrument.venue,
                    instrument.asset_class,
                    instrument.quote_currency,
                    instrument.base_currency,
                    instrument.underlying_id,
                    instrument.raw_symbol,
                    json.dumps(instrument.metadata, sort_keys=True),
                ],
            )

    def get_source(self, source_id: str) -> DataSource | None:
        entry = self.registered_sources((source_id,)).get(source_id)
        return entry.source if entry else None

    def list_sources(self) -> list[DataSource]:
        return [entry.source for entry in self.registered_sources().values()]

    def registered_sources(
        self, source_ids: tuple[str, ...] | None = None,
    ) -> dict[str, RegisteredSource]:
        """Read the dataset paths and clocks for a whole report in one registry query."""
        where = "" if source_ids is None else "WHERE source_id = ANY(?::VARCHAR[])"
        with self.connection() as con:
            rows = con.execute(
                f"""
                SELECT source_id, provider, dataset, source_type, expected_interval_s,
                       description, metadata_json, parquet_path
                FROM quantos_sources {where} ORDER BY source_id
                """,
                [] if source_ids is None else [list(source_ids)],
            ).fetchall()
        return {
            row[0]: RegisteredSource(
                source=DataSource(
                    source_id=row[0], provider=row[1], dataset=row[2], source_type=row[3],
                    expected_interval_s=row[4], description=row[5], metadata=json.loads(row[6]),
                ),
                parquet_path=row[7],
            )
            for row in rows
        }

    def list_instruments(self) -> list[Instrument]:
        with self.connection() as con:
            rows = con.execute(
                """
                SELECT instrument_id, symbol, venue, asset_class, quote_currency, base_currency,
                       underlying_id, raw_symbol, metadata_json
                FROM quantos_instruments ORDER BY instrument_id
                """
            ).fetchall()
        return [
            Instrument(
                instrument_id=row[0],
                symbol=row[1],
                venue=row[2],
                asset_class=row[3],
                quote_currency=row[4],
                base_currency=row[5],
                underlying_id=row[6],
                raw_symbol=row[7],
                metadata=json.loads(row[8]),
            )
            for row in rows
        ]

    def source_parquet_path(self, source_id: str) -> str | None:
        with self.connection() as con:
            row = con.execute(
                "SELECT parquet_path FROM quantos_sources WHERE source_id = ?",
                [source_id],
            ).fetchone()
        return None if row is None else row[0]

    def query_as_of(
        self,
        source_id: str,
        *,
        as_of: datetime,
        timestamp_column: str,
        instrument_column: str | None = None,
        instrument_id: str | None = None,
        columns: tuple[str, ...] | None = None,
        limit: int = 1,
        registration: RegisteredSource | None = None,
        require_text_instrument: bool = False,
    ) -> list[dict[str, Any]]:
        """Return the latest event versions already available by the requested instant."""
        if as_of.utcoffset() is None:
            raise ValueError("as_of must be timezone-aware")
        as_of = as_of.astimezone(UTC)
        if limit < 1:
            raise ValueError("limit must be positive")
        self._require_identifier(timestamp_column)
        if instrument_column is not None:
            self._require_identifier(instrument_column)
        if require_text_instrument and instrument_id is None:
            raise ValueError("an exact instrument_id is required")
        if instrument_id is not None and instrument_column is None:
            raise ValueError("instrument_column is required when instrument_id is supplied")

        projection = "*"
        if columns:
            for column in columns:
                self._require_identifier(column)
            projection = ", ".join(columns)

        if registration is None:
            registration = self.registered_sources((source_id,)).get(source_id)
        if registration is None or registration.parquet_path is None:
            raise KeyError(f"source has no registered parquet dataset: {source_id}")
        if registration.source.source_id != source_id:
            raise ValueError("registration belongs to a different source")
        parquet_path = registration.parquet_path
        if _relative_parquet(parquet_path):
            # Legacy rows did not record their registration directory.
            raise SourceAvailabilityError(
                f"{source_id} needs re-registration of relative Parquet path"
            )
        metadata = registration.source.metadata
        with _verified_parquet(registration), self.connection() as con:
            availability = metadata.get("availability_column", "ts_received")
            sequence = metadata.get("sequence_column")
            self._require_identifier(availability)
            # The digest covers file bytes only. Hive keys in the path can
            # otherwise override stored values, including the instrument and prices.
            scan = "read_parquet(?)"
            if "parquet_sha256" in metadata:
                scan = "read_parquet(?, hive_partitioning = false)"
            with _parquet_read(source_id, "open"):
                fields = con.execute(f"DESCRIBE SELECT * FROM {scan}", [parquet_path]).fetchall()
            schema = {row[0]: row[1] for row in fields}
            for clock in (timestamp_column, availability):
                if schema.get(clock) != "TIMESTAMP WITH TIME ZONE":
                    raise SourceAvailabilityError(
                        f"{source_id} needs a timezone-aware {clock} column for point-in-time reads"
                    )
            # A source with a changed schema is unavailable for this projection,
            # not a reason to discard other sources in the same snapshot.
            required = set(columns or ())
            if instrument_id is not None:
                required.add(instrument_column)
            missing = sorted(required.difference(schema))
            if missing:
                raise SourceAvailabilityError(
                    f"{source_id} is missing requested fields: {', '.join(missing)}"
                )
            # A numeric key could make DuckDB coerce a text ID like "001" to 1.
            if require_text_instrument and schema.get(instrument_column) != "VARCHAR":
                raise SourceAvailabilityError(f"{source_id} needs a text instrument column")
            order = [f"{timestamp_column} DESC", f"{availability} DESC"]
            if sequence is not None:
                self._require_identifier(sequence)
                if sequence not in schema:
                    raise SourceAvailabilityError(f"{source_id} is missing revision sequence {sequence}")
                order.append(f"{sequence} DESC NULLS LAST")

            where = [f"{timestamp_column} <= ?", f"{availability} <= ?"]
            params: list[Any] = [parquet_path, as_of, as_of]
            if instrument_id is not None:
                where.append(f"{instrument_column} = ?")
                params.append(instrument_id)
            params.append(limit)
            query = f"""
                SELECT {projection} FROM {scan}
                WHERE {" AND ".join(where)}
                ORDER BY {", ".join(order)} LIMIT ?
            """
            with _parquet_read(source_id, "read"):
                result = con.execute(query, params)
                names = [description[0] for description in result.description]
                return [dict(zip(names, row, strict=True)) for row in result.fetchall()]

    @staticmethod
    def _require_identifier(value: str) -> None:
        if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
            raise ValueError(f"invalid column identifier: {value}")
