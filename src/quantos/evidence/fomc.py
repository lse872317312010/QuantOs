"""Project a cited FOMC statement paragraph into the existing evidence engine."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Any

from quantos.contracts import Evidence, EvidenceDomain
from quantos.data.fomc import SOURCE_FAMILY, FomcArchive, StatementVersion
from quantos.learning import EvidenceLink, EvidenceRole, KnowledgeKind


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
        link = self._link(version)
        return (Evidence(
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
        ),)
