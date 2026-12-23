"""Recheck the approved October 2026 FOMC evidence against a saved official HTML page."""

import argparse
import json
import re
import sys
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb
from verify_p1_pair import (
    BODY_END,
    BODY_SHA,
    BODY_START,
    CITATIONS,
    PUBLISHED,
    TICK,
    URI,
    _check_paragraphs,
)

from quantos.data import AnalyticalCatalog
from quantos.data.catalog import SourceAvailabilityError
from quantos.data.fomc import FomcArchive, StatementVersion
from quantos.evidence.fomc import FomcStatementEvidenceProvider, resolve_fomc_link
from quantos.learning import EvidenceRole

BODY_BYTES = BODY_END - BODY_START


def _review(archive: FomcArchive, version: StatementVersion) -> list[dict]:
    cutoff = version.available_at
    for version_id in (None, BODY_SHA):
        try:
            archive.as_of(URI, cutoff - TICK, version_id=version_id)
        except SourceAvailabilityError as exc:
            if not str(exc).startswith("no matching FOMC statement version"):
                raise
        else:
            raise ValueError("statement visible before availability")
    if archive.as_of(URI, cutoff) != version:
        raise ValueError("statement changed on reopening")

    # Check the active observations as in #23, then replay each exact citation.
    digests = _check_paragraphs(archive, version, cutoff)
    paragraphs = []
    for number, evidence_id in CITATIONS.items():
        provider = FomcStatementEvidenceProvider(archive, URI, number)
        link = provider.evidence_link(cutoff, version_id=BODY_SHA)
        recovered = resolve_fomc_link(archive, link, as_of=cutoff)
        if (
            link.evidence_id != evidence_id
            or link.role != EvidenceRole.CONTEXT
            or sha256(recovered.summary.encode("utf-8")).hexdigest() != digests.get(number)
            or provider.collect_evidence(instrument="FOMC", as_of=cutoff, context={}) != (recovered,)
        ):
            raise ValueError(f"citation replay mismatch at paragraph {number}")
        paragraphs.append(
            {"number": number, "text": recovered.summary, "evidenceId": link.evidence_id}
        )
    return paragraphs


def verify(page: bytes) -> dict:
    # Match the approved bytes even when the publisher changes its surrounding page template.
    for match in re.finditer(b"<p>", page):
        start = match.start()
        body = page[start : start + BODY_BYTES]
        if sha256(body).hexdigest() == BODY_SHA:
            break
    else:
        raise ValueError("saved page does not contain the approved statement version")

    with TemporaryDirectory() as scratch:
        path = Path(scratch) / "audit.duckdb"
        archive = FomcArchive(AnalyticalCatalog(path))
        version = archive.record(URI, body, published_at=PUBLISHED, first_seen_at=datetime.now(UTC))
        paragraphs = _review(FomcArchive(AnalyticalCatalog(path)), version)

    return {
        "url": URI,
        "attribution": version.attribution,
        "pageSha256": sha256(page).hexdigest(),
        "pageBytes": len(page),
        "bodyStart": start,
        "bodyBytes": len(body),
        "bodySha256": BODY_SHA,
        "extraction": version.extraction_version,
        "paragraphs": paragraphs,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "page", type=Path, help="saved official HTML page or exact approved fragment"
    )
    args, extra = parser.parse_known_args(argv)
    if extra:
        parser.error("expected a single saved page or approved fragment")
    try:
        report = verify(args.page.read_bytes())
        print(json.dumps(report, ensure_ascii=False, indent=2))
    except (OSError, RuntimeError, ValueError, duckdb.Error) as exc:
        # File and database diagnostics may contain a private path or source text.
        print(f"Verification failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
