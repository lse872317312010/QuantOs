"""Recheck the approved October 2026 FOMC evidence against a saved official HTML page."""

import argparse
import json
import re
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from quantos.data import AnalyticalCatalog
from quantos.data.fomc import FomcArchive
from quantos.evidence.fomc import FomcStatementEvidenceProvider

URI = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm"
PUBLISHED = datetime(2026, 10, 28, 18, tzinfo=UTC)
BODY_BYTES = 1182
BODY_SHA = "c1a58ed9cf669a729807068c3d0eb8c903a6886d25f78aa7c6a00534a2b2552b"
PARAGRAPH_TWO_ID = "a5464a08efbd328c1577c930bdf146201d4220dc35da083b338e350884a74a9e"


def verify(page: bytes) -> dict:
    # Match the approved bytes even when the publisher changes its surrounding page template.
    for match in re.finditer(b"<p>", page):
        start = match.start()
        body = page[start : start + BODY_BYTES]
        if sha256(body).hexdigest() == BODY_SHA:
            break
    else:
        raise ValueError("saved page does not contain the approved statement version")

    paragraphs = []
    with TemporaryDirectory() as scratch:
        archive = FomcArchive(AnalyticalCatalog(Path(scratch) / "audit.duckdb"))
        version = archive.record(URI, body, published_at=PUBLISHED, first_seen_at=datetime.now(UTC))
        for number in (1, 2, 5):
            provider = FomcStatementEvidenceProvider(archive, URI, number)
            (evidence,) = provider.collect_evidence(
                instrument="FOMC", as_of=version.available_at, context={}
            )
            link = provider.evidence_link(version.available_at, version_id=BODY_SHA)
            if link.evidence_id != evidence.metadata["evidence_id"]:
                raise ValueError(f"inconsistent evidence ID at paragraph {number}")
            if number == 2 and link.evidence_id != PARAGRAPH_TWO_ID:
                raise ValueError("paragraph 2 does not match the archived evidence ID")
            paragraphs.append(
                {"number": number, "text": evidence.summary, "evidenceId": link.evidence_id}
            )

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


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "page", type=Path, help="saved official HTML page or exact approved fragment"
    )
    args = parser.parse_args()
    try:
        report = verify(args.page.read_bytes())
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Verification failed: {exc}\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))
