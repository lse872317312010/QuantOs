"""Project a cited FOMC statement paragraph into the existing evidence engine."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from typing import Any

from quantos.contracts import Evidence, EvidenceDomain
from quantos.data.catalog import SourceAvailabilityError
from quantos.data.fomc import SOURCE_FAMILY, FomcArchive, StatementVersion
from quantos.learning import EvidenceLink, EvidenceRole, KnowledgeKind
from quantos.time import as_utc


@dataclass(frozen=True, slots=True)
class FomcStatementEvidenceProvider:
    archive: FomcArchive
    canonical_uri: str
    paragraph_number: int

    name = SOURCE_FAMILY

    def _link(self, version: StatementVersion) -> EvidenceLink:
        identity = json.dumps((
            version.canonical_uri, version.version_id, self.paragraph_number,
            version.extraction_version,
        ))
        return EvidenceLink(
            evidence_id=sha256(identity.encode("utf-8")).hexdigest(),
            source_uri=version.canonical_uri,
            source_family=version.source_family,
            content_sha256=version.version_id,
            published_at=version.published_at,
            first_seen_at=version.first_seen_at,
            recorded_at=version.recorded_at,
            kind=KnowledgeKind.OBSERVATION,
            role=EvidenceRole.CONTEXT,
        )

    def evidence_link(self, as_of: datetime, *, version_id: str | None = None) -> EvidenceLink:
        version = self.archive.as_of(self.canonical_uri, as_of, version_id=version_id)
        version.paragraph(self.paragraph_number)
        return self._link(version)

    def collect_evidence(
        self, *, instrument: str, as_of: datetime, context: dict[str, Any],
    ) -> tuple[Evidence, ...]:
        version = self.archive.as_of(self.canonical_uri, as_of)
        summary = version.paragraph(self.paragraph_number)
        return (self._observation(version, summary, self._link(version)),)

    def _observation(
        self, version: StatementVersion, summary: str, link: EvidenceLink,
    ) -> Evidence:
        return Evidence(
            domain=EvidenceDomain.EVENT,
            source=self.name,
            summary=summary,
            observed_at=link.published_at,
            available_at=link.available_at,
            confidence=0.0,
            metadata={
                "evidence_id": link.evidence_id,
                "canonical_uri": version.canonical_uri,
                "source_family": version.source_family,
                "version_id": version.version_id,
                "supersedes_version_id": version.supersedes_version_id,
                "raw_storage_path": self.archive.raw_storage_path,
                "raw_storage_table": "quantos_fomc_statements",
                "paragraph_number": self.paragraph_number,
                "extraction_version": version.extraction_version,
                "license_uri": version.license_uri,
                "attribution": version.attribution,
                "published_at": link.published_at.isoformat(),
                "first_seen_at": link.first_seen_at.isoformat(),
                "recorded_at": link.recorded_at.isoformat(),
                "available_at": link.available_at.isoformat(),
                "kind": link.kind.value,
                "role": link.role.value,
            },
        )


def resolve_fomc_link(archive: FomcArchive, link: EvidenceLink, *, as_of: datetime) -> Evidence:
    """Replay a saved observation without a snapshot, paragraph number or latest-version fallback.

    A hypothesis can use the observation as support or counterevidence. Its role
    belongs to that hypothesis. The source always returns neutral context.
    """
    version = archive.as_of(link.source_uri, as_of, version_id=link.content_sha256)
    expected = replace(link, role=EvidenceRole.CONTEXT)
    for number, summary in enumerate(version.paragraphs(), start=1):
        provider = FomcStatementEvidenceProvider(archive, version.canonical_uri, number)
        candidate = provider._link(version)
        if candidate == expected:
            return provider._observation(version, summary, candidate)
    raise SourceAvailabilityError("FOMC citation does not match the archived observation")


@dataclass(frozen=True, slots=True)
class FomcCitation:
    paragraph: int
    link: EvidenceLink


@dataclass(frozen=True, slots=True)
class FomcRelease:
    """The release observation is valid at publication, not at a later market event."""

    version_id: str
    revision: int
    supersedes_version_id: str | None
    extraction_version: str
    valid_at: datetime
    available_at: datetime
    superseded_at: datetime | None
    citations: tuple[FomcCitation, ...]


@dataclass(frozen=True, slots=True)
class FomcTimeline:
    """One statement event and only the revisions known at the requested instant."""

    entity = "Federal Open Market Committee"
    source_family = SOURCE_FAMILY

    event_uri: str
    as_of: datetime
    active: FomcRelease
    history: tuple[FomcRelease, ...]


def fomc_timeline(archive: FomcArchive, uri: str, as_of: datetime) -> FomcTimeline:
    """Project neutral references from a single archive snapshot without copying text.

    The current-knowledge interval is [available_at, superseded_at). Revisions
    admitted together retain their order, with only the last one current.
    """
    cutoff = as_utc(as_of)
    versions = archive.history_as_of(uri, cutoff, max_versions=8, max_body_bytes=8192)
    releases = []
    for i, version in enumerate(versions):
        paragraphs = version.paragraphs()
        if len(paragraphs) > 16:
            raise SourceAvailabilityError("FOMC release exceeds paragraph limit")
        citations = tuple(
            FomcCitation(n, FomcStatementEvidenceProvider(archive, uri, n)._link(version))
            for n in range(1, len(paragraphs) + 1)
        )
        releases.append(
            FomcRelease(
                version_id=version.version_id,
                revision=version.revision,
                supersedes_version_id=version.supersedes_version_id,
                extraction_version=version.extraction_version,
                valid_at=version.published_at,
                available_at=version.available_at,
                superseded_at=versions[i + 1].available_at if i + 1 < len(versions) else None,
                citations=citations,
            )
        )
    return FomcTimeline(uri, cutoff, releases[-1], tuple(releases[:-1]))
