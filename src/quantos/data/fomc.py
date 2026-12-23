"""Local archive for the approved Federal Reserve FOMC statement body."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from html.parser import HTMLParser
from pathlib import Path

from quantos.time import as_utc

from .catalog import AnalyticalCatalog, SourceAvailabilityError

SOURCE_FAMILY = "federal-reserve.fomc"
ATTRIBUTION = "Board of Governors of the Federal Reserve System"
LICENSE_URI = "https://www.federalreserve.gov/disclaimer.htm"
EXTRACTION_VERSION = "fomc-html-paragraph-v1"
_URI = re.compile(
    r"https://www\.federalreserve\.gov/newsevents/pressreleases/monetary[0-9]{8}a\.htm"
)
_INLINE = {"a", "b", "em", "i", "span", "strong", "sub", "sup"}


class _Paragraphs(HTMLParser):
    """Extract paragraphs from a curated body fragment without following links."""

    def __init__(self) -> None:
        super().__init__()
        self.paragraphs: list[str] = []
        self.parts: list[str] | None = None
        self.open_tags: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "p" and self.parts is None:
            self.parts = []
        elif tag == "br" and self.parts is not None:
            self.parts.append(" ")
            return
        elif self.parts is None or tag not in _INLINE:
            raise ValueError(f"unexpected tag in approved statement body: {tag}")
        self.open_tags.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "br":
            raise ValueError(f"unexpected self-closing tag in statement body: {tag}")
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if not self.open_tags or self.open_tags.pop() != tag:
            raise ValueError(f"unbalanced tag in statement body: {tag}")
        if tag == "p":
            assert self.parts is not None
            paragraph = " ".join("".join(self.parts).split())
            if paragraph:
                self.paragraphs.append(paragraph)
            self.parts = None

    def handle_data(self, data: str) -> None:
        if self.parts is not None:
            self.parts.append(data)
        elif data.strip():
            raise ValueError("statement text must be inside a paragraph")


def _paragraphs(body: bytes) -> list[str]:
    parser = _Paragraphs()
    parser.feed(body.decode("utf-8"))
    parser.close()
    if parser.open_tags or not parser.paragraphs:
        raise ValueError("statement body must contain complete HTML paragraphs")
    return parser.paragraphs


def _require_uri(uri: str) -> None:
    if not _URI.fullmatch(uri):
        raise ValueError("expected a canonical Federal Reserve FOMC statement URI")


def _archive_clock(value: datetime) -> datetime:
    """DuckDB TIMESTAMPTZ truncates finer clocks, which can expose a release early."""
    instant = as_utc(value)
    stored = datetime.combine(instant.date(), instant.timetz())
    if instant != stored:
        raise ValueError("statement timestamps must be exactly representable in microseconds")
    return stored


@dataclass(frozen=True, slots=True)
class StatementVersion:
    canonical_uri: str
    version_id: str
    supersedes_version_id: str | None
    revision: int
    published_at: datetime
    first_seen_at: datetime
    recorded_at: datetime
    available_at: datetime
    extraction_version: str
    raw_body: bytes
    source_family: str
    license_uri: str
    attribution: str

    def __post_init__(self) -> None:
        if sha256(self.raw_body).hexdigest() != self.version_id:
            raise SourceAvailabilityError("statement body SHA-256 mismatch")
        if (self.source_family, self.license_uri, self.attribution) != (
            SOURCE_FAMILY, LICENSE_URI, ATTRIBUTION,
        ):
            raise SourceAvailabilityError("statement source metadata mismatch")
        published = as_utc(self.published_at)
        seen = as_utc(self.first_seen_at)
        recorded = as_utc(self.recorded_at)
        if recorded < seen:
            raise SourceAvailabilityError("statement recorded_at precedes first_seen_at")
        if as_utc(self.available_at) != max(published, seen, recorded):
            raise SourceAvailabilityError("statement available_at mismatch")

    def paragraphs(self) -> tuple[str, ...]:
        """Return all numbered paragraphs using this version's extractor."""
        if self.extraction_version != EXTRACTION_VERSION:
            raise SourceAvailabilityError("unsupported statement extraction version")
        return tuple(_paragraphs(self.raw_body))

    def paragraph(self, number: int) -> str:
        paragraphs = self.paragraphs()
        if type(number) is not int or not 1 <= number <= len(paragraphs):
            raise SourceAvailabilityError(f"statement paragraph {number} is missing")
        return paragraphs[number - 1]


def _verified_versions(rows: Iterable[tuple]) -> Iterator[StatementVersion]:
    """Validate each revision and its link to the previously visible one."""
    parent = None
    for number, row in enumerate(rows, start=1):
        version = StatementVersion(*row)
        if version.revision != number or version.supersedes_version_id != (
            parent.version_id if parent else None
        ):
            raise SourceAvailabilityError("broken FOMC statement revision chain")
        if parent and (
            version.first_seen_at < parent.first_seen_at
            or version.recorded_at < parent.recorded_at
            or version.available_at < parent.available_at
        ):
            raise SourceAvailabilityError("FOMC statement revision clocks moved backwards")
        yield version
        parent = version


def _checked_chain(rows: list[tuple], *, stop_at: str | None) -> StatementVersion | None:
    """An exact citation only needs its prefix. Appends require the entire chain."""
    head = None
    for head in _verified_versions(rows):
        if head.version_id == stop_at:
            break
    return head


# Include a row if either clock says it is due. StatementVersion checks both.
# Filtering solely on stored available_at can revive a superseded version.
_VISIBLE_REVISIONS = """
    FROM quantos_fomc_statements
    WHERE canonical_uri = ?
      AND (available_at <= ? OR greatest(published_at, first_seen_at, recorded_at) <= ?)
    ORDER BY revision
"""


class FomcArchive:
    """Append-only statement versions in the existing local DuckDB catalog."""

    def __init__(self, catalog: AnalyticalCatalog) -> None:
        self.catalog = catalog
        self.raw_storage_path = str(Path(catalog.path).resolve())
        with catalog.connection() as con:
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS quantos_fomc_statements (
                    canonical_uri VARCHAR NOT NULL,
                    version_id VARCHAR NOT NULL,
                    supersedes_version_id VARCHAR,
                    revision INTEGER NOT NULL,
                    published_at TIMESTAMPTZ NOT NULL,
                    first_seen_at TIMESTAMPTZ NOT NULL,
                    recorded_at TIMESTAMPTZ NOT NULL,
                    available_at TIMESTAMPTZ NOT NULL,
                    extraction_version VARCHAR NOT NULL,
                    raw_body BLOB NOT NULL,
                    source_family VARCHAR NOT NULL,
                    license_uri VARCHAR NOT NULL,
                    attribution VARCHAR NOT NULL,
                    PRIMARY KEY (canonical_uri, version_id),
                    UNIQUE (canonical_uri, revision)
                )
                """
            )

    def record(
        self,
        canonical_uri: str,
        body: bytes,
        *,
        published_at: datetime,
        first_seen_at: datetime,
        supersedes_version_id: str | None = None,
    ) -> StatementVersion:
        """Store exact, operator-verified body bytes and timestamp this local write."""
        _require_uri(canonical_uri)
        published_at, first_seen_at = _archive_clock(published_at), _archive_clock(first_seen_at)
        if not isinstance(body, bytes):
            raise TypeError("statement body must be bytes")
        digest = sha256(body).hexdigest()
        with self.catalog.transaction() as con:
            rows = con.execute(
                """
                SELECT * FROM quantos_fomc_statements
                WHERE canonical_uri = ? ORDER BY revision
                """,
                [canonical_uri],
            ).fetchall()
            head = _checked_chain(rows, stop_at=digest)
            if head and head.version_id == digest:
                return head
            if supersedes_version_id != (head.version_id if head else None):
                raise ValueError("revision must reference the current statement version")

            _paragraphs(body)
            recorded_at = datetime.now(UTC)
            if first_seen_at > recorded_at:
                raise ValueError("recorded_at cannot precede first_seen_at")
            available_at = max(published_at, first_seen_at, recorded_at)
            # A future release can mask a local clock rollback in available_at.
            if head and (
                first_seen_at < head.first_seen_at
                or recorded_at < head.recorded_at
                or available_at < head.available_at
            ):
                raise ValueError("revision clocks cannot move backwards")
            values = (
                canonical_uri, digest, supersedes_version_id, head.revision + 1 if head else 1,
                published_at, first_seen_at, recorded_at, available_at, EXTRACTION_VERSION,
                body, SOURCE_FAMILY, LICENSE_URI, ATTRIBUTION,
            )
            con.execute(
                """
                INSERT INTO quantos_fomc_statements VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                values,
            )
            return StatementVersion(*values)

    def as_of(
        self, canonical_uri: str, cutoff: datetime, *, version_id: str | None = None,
    ) -> StatementVersion:
        """Resolve the latest known version or the exact version cited by evidence."""
        _require_uri(canonical_uri)
        cutoff = as_utc(cutoff)
        with self.catalog.connection() as con:
            rows = con.execute(
                "SELECT * " + _VISIBLE_REVISIONS,
                [canonical_uri, cutoff, cutoff],
            ).fetchall()
        version = _checked_chain(rows, stop_at=version_id)
        if version is None or (version_id is not None and version.version_id != version_id):
            raise SourceAvailabilityError("no matching FOMC statement version available at cutoff")
        return version

    def history_as_of(
        self, canonical_uri: str, cutoff: datetime, *, max_versions: int, max_body_bytes: int,
    ) -> tuple[StatementVersion, ...]:
        """Read one complete, bounded snapshot. Never reveal a pending successor."""
        _require_uri(canonical_uri)
        cutoff = as_utc(cutoff)
        if any(type(n) is not int or n <= 0 for n in (max_versions, max_body_bytes)):
            raise ValueError("history limits must be positive integers")
        # A single statement gives one DuckDB snapshot. Count one extra row to detect
        # truncation, and do not materialize an over-budget body in Python.
        with self.catalog.connection() as con:
            rows = con.execute(
                """
                SELECT octet_length(raw_body), * REPLACE (
                    CASE WHEN octet_length(raw_body) <= ? THEN raw_body END AS raw_body
                )
                """ + _VISIBLE_REVISIONS + " LIMIT ?",
                [max_body_bytes, canonical_uri, cutoff, cutoff, max_versions + 1],
            ).fetchall()
        if not rows:
            raise SourceAvailabilityError("no matching FOMC statement version available at cutoff")
        if len(rows) > max_versions or any(row[0] > max_body_bytes for row in rows):
            raise SourceAvailabilityError("FOMC history exceeds revision or body limit")
        return tuple(_verified_versions(row[1:] for row in rows))
