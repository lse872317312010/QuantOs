"""Offline retrieval for fixed FOMC questions. No graph labels, model or network calls."""

from __future__ import annotations

import argparse
import json
import re
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from probe_p2_graphiti import BODY_SHA, PUBLISHED, TICK, URI

from quantos.data import AnalyticalCatalog
from quantos.data.catalog import SourceAvailabilityError
from quantos.data.fomc import EXTRACTION_VERSION, FomcArchive, _paragraphs
from quantos.evidence.fomc import FomcStatementEvidenceProvider
from quantos.time import as_utc

# The grammar intentionally abstains on unfamiliar wording. Match entire dissent clauses.
_VOTE = re.compile(
    r"The (?:Federal Open Market )?Committee approved the following statement "
    r"for release by a ([1-9][0-9]?) *[-–—] *([0-9]{1,2}) vote[:.]"
)
_ACTION = r"(maintain|raise|lower) the target range for the federal funds rate"
_DECISION = re.compile(r"The Committee decided to " + _ACTION + r"(?=[ .,])")
_NAME = r"[A-Z][a-z]{1,30}(?: [A-Z]\.)? [A-Z][a-z]{1,30}"
_DISSENT = re.compile(
    r"Voting against the monetary policy action (?:was|were) "
    + _NAME
    + r"(?: and "
    + _NAME
    + r")?, who preferred to "
    + _ACTION
    + r"(?: by [0-9]{1,2}(?:/[1-9][0-9]?)? percentage points?)?(?: at this meeting)?"
    r"(?: because (inflation remained elevated|employment weakened))?\."
)
_SHORT = re.compile(r"(?:One member|[1-9][0-9]? members) voted against the (?:decision|action)\.")
_KEYWORDS = re.compile(r"\b(against|inflation|employment)\b")
MAX_BYTES = 8192
MAX_PARAGRAPHS = 16


def signals(text: str) -> dict:
    if vote := _VOTE.fullmatch(text):
        return {"tally": [int(v) for v in vote.groups()]}
    if decision := _DECISION.match(text):
        return {"decision": decision[1]}
    if _SHORT.fullmatch(text):
        return {"explicitDissent": True}
    if dissent := _DISSENT.fullmatch(text):
        return {"preference": dissent[1], "statedReason": dissent[2]}
    return {}


def retrieve(archive: FomcArchive, cutoff: datetime) -> dict:
    """Read the authoritative active revision before extracting *any* features."""
    cutoff = as_utc(cutoff)
    version = archive.as_of(URI, cutoff)
    if len(version.raw_body) > MAX_BYTES or version.extraction_version != EXTRACTION_VERSION:
        raise ValueError("unsupported statement body or extraction version")
    paragraphs = _paragraphs(version.raw_body)
    if len(paragraphs) > MAX_PARAGRAPHS:
        raise ValueError("paragraph limit exceeded")
    rows = []
    for number, text in enumerate(paragraphs, 1):
        provider = FomcStatementEvidenceProvider(archive, URI, number)
        link = provider.evidence_link(cutoff, version_id=version.version_id)
        if link.available_at != version.available_at or link.content_sha256 != version.version_id:
            raise ValueError("citation does not resolve to the active revision")
        rows.append(
            {
                "paragraph": number,
                "id": link.evidence_id,
                "keywords": sorted(set(_KEYWORDS.findall(text.lower()))),
                "signals": signals(text),
            }
        )

    tallies = {tuple(r["signals"]["tally"]) for r in rows if "tally" in r["signals"]}
    decisions = {r["signals"]["decision"] for r in rows if "decision" in r["signals"]}
    dissent = any("preference" in r["signals"] or "explicitDissent" in r["signals"] for r in rows)
    if len(tallies) > 1 or len(decisions) > 1 or (dissent and any(n == 0 for _, n in tallies)):
        status = "conflict"
    elif dissent or any(n > 0 for _, n in tallies):
        status = "dissent-candidate"
    else:
        status = "insufficient"
    return {
        "cutoff": cutoff.isoformat(),
        "available": version.available_at.isoformat(),
        "version": version.version_id,
        "extraction": version.extraction_version,
        "status": status,
        "rows": rows,
    }


def run(body_path: Path | None) -> dict:
    if body_path is not None:
        with body_path.open("rb") as f:
            body = f.read(1183)
        if len(body) != 1182 or sha256(body).hexdigest() != BODY_SHA:
            raise ValueError("expected the approved P1 statement body")
        inputs = [body]
    else:
        # Explicit motives are invented for these controls only.
        inputs = [
            (
                b"<p>Inflation remains elevated.</p>"
                b"<p>Voting against the monetary policy action was Alex Example, who preferred "
                b"to lower the target range for the federal funds rate because employment weakened.</p>"
            ),
            (
                b"<p>Voting against the monetary policy action was Alex Example, who preferred "
                b"to raise the target range for the federal funds rate because inflation remained "
                b"elevated.</p><p>Employment was unchanged.</p>"
            ),
            b"<p>No member voted against the action.</p>",
            b"<p>One member voted against the decision.</p>",
            b"<p>The measure passed with a lone dissenter.</p>",
        ]
    with TemporaryDirectory() as folder:
        catalog = AnalyticalCatalog(Path(folder) / "sample.duckdb")
        archive = FomcArchive(catalog)
        versions = []
        for body in inputs:
            v = archive.record(
                URI,
                body,
                published_at=PUBLISHED if body_path else datetime(2020, 1, 1, tzinfo=UTC),
                first_seen_at=datetime.now(UTC),
                supersedes_version_id=versions[-1].version_id if versions else None,
            )
            if versions and versions[-1].available_at >= v.available_at:
                raise ValueError("need distinct observation times")
            versions.append(v)

        def replay(source):
            try:
                retrieve(source, versions[0].available_at - TICK)
            except SourceAvailabilityError as error:
                if not str(error).startswith("no matching FOMC statement version"):
                    raise
            else:
                raise ValueError("premature first version")
            frames = []
            for i, v in enumerate(versions):
                if i:
                    before = retrieve(source, v.available_at - TICK)
                    if before["version"] != versions[i - 1].version_id:
                        raise ValueError("incorrect revision before boundary")
                current = retrieve(source, v.available_at)
                if current["version"] != v.version_id:
                    raise ValueError("incorrect active revision")
                if body_path is None:
                    current["fixture"] = _paragraphs(v.raw_body)
                frames.append(current)
            return frames

        frames = replay(archive)
        if replay(FomcArchive(catalog)) != frames:
            raise ValueError("inconsistent replay")
        return {
            "mode": "p1-offline-copy" if body_path else "synthetic",
            "source": URI if body_path else "synthetic.example",
            "frames": frames,
            "replayEqual": True,
            "beforeFirstBlocked": True,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--p1-body", type=Path)
    print(json.dumps(run(parser.parse_args().p1_body), indent=2))
