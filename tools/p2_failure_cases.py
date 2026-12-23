"""Retrospective FOMC errors visible at a cutoff, using the original frozen annotations.

Only the underlying observations have historical availability. The labels and
vote-group interpretation are for review today. They never enter the detector.
"""

from datetime import datetime
from hashlib import sha256
from pathlib import Path
from zoneinfo import ZoneInfo

import evaluate_p2_dissent as evaluation
from probe_p2_vote_groups import _scan_version, cited_preference

from quantos.data.catalog import SourceAvailabilityError
from quantos.data.fomc import FomcArchive, StatementVersion
from quantos.evidence.fomc import FomcStatementEvidenceProvider, resolve_fomc_link
from quantos.learning import EvidenceLink
from quantos.time import as_utc


def _vote(
    version: StatementVersion, links: dict[int, EvidenceLink], against: tuple[int, ...]
) -> dict:
    # Same scanner as cited_roll_call, retaining its abstention reason and using
    # only links already resolved against this version.
    counts, _, roll = _scan_version(version, links.__getitem__)
    result = {
        "count_status": counts["status"],
        "paragraph": None,
        "id": None,
        "named_supporters": None,
        "named_dissenters": None,
        "absent": None,
        "groups": None,
        "release_vote": None,
        "stated_reason": None,
    }
    if roll is None:
        return result
    vote = roll.vote
    if vote.paragraph not in against or links[vote.paragraph] != vote.link:
        raise ValueError("roll call differs from the annotated source")
    text = version.paragraph(vote.paragraph)
    result.update(
        paragraph=vote.paragraph,
        id=vote.link.evidence_id,
        named_supporters=len(roll.supporters) if roll.supporters is not None else None,
        named_dissenters=sum(len(g.voters) for g in vote.groups),
        absent=len(roll.absent) if roll.absent is not None else None,
        groups=[cited_preference(group, text) for group in vote.groups],
    )
    if roll.tally is not None:
        tally = roll.tally
        result["release_vote"] = {
            "paragraph": tally.paragraph,
            "id": tally.link.evidence_id,
            "for": tally.votes_for,
            "against": tally.votes_against,
        }
    return result


def _document(
    archive: FomcArchive, version: StatementVersion, case: evaluation.Case, cutoff: datetime
) -> dict:
    rows = evaluation.project(archive, version)
    # Reuse the frozen evaluator's coverage checks before applying its labels.
    evaluation.score([rows], (case,))
    links = {}
    false_positives, misses, candidates = [], [], []
    for n, (row, text) in enumerate(zip(rows, version.paragraphs(), strict=True), 1):
        provider = FomcStatementEvidenceProvider(archive, version.canonical_uri, n)
        link = provider._link(version)
        evidence = resolve_fomc_link(archive, link, as_of=cutoff)
        if (
            row["id"] != link.evidence_id
            or evidence.metadata["evidence_id"] != link.evidence_id
            or evidence.metadata["paragraph_number"] != n
            or evidence.available_at != version.available_at
            or evidence.summary != text
        ):
            raise ValueError("projected paragraph does not match its citation")
        links[n] = link
        citation = {"paragraph": n, "id": link.evidence_id}
        if row["keywords"] and n not in case.against:
            false_positives.append(citation)
        if not row["structure"] and n in case.against:
            misses.append(citation)
        if "decision" in row["signals"]:
            candidates.append({**citation, "direction": row["signals"]["decision"]})

    number, expected = case.decision
    directions = [expected, *(c["direction"] for c in candidates)]
    if any(d not in ("maintain", "lower", "raise") for d in directions):
        raise ValueError("unexpected decision direction")
    return {
        "day": case.day,
        "uri": version.canonical_uri,
        "version": version.version_id,
        "extraction": version.extraction_version,
        "source_family": version.source_family,
        "citation_kind": links[number].kind.value,
        "citation_role": links[number].role.value,
        "published_at": version.published_at.isoformat(),
        "first_seen_at": version.first_seen_at.isoformat(),
        "recorded_at": version.recorded_at.isoformat(),
        "available_at": version.available_at.isoformat(),
        "keyword_false_positives": false_positives,
        "structure_misses": misses,
        "decision": {
            "paragraph": number,
            "id": links[number].evidence_id,
            "expected": expected,
            "matched": [(c["paragraph"], c["direction"]) for c in candidates] == [case.decision],
            "candidates": candidates,
        },
        "vote": _vote(version, links, case.against),
    }


def _visible(
    archive: FomcArchive, cutoff: datetime
) -> list[tuple[evaluation.Case, StatementVersion]]:
    visible = []
    for case in evaluation.COHORT:
        uri = f"https://www.federalreserve.gov/newsevents/pressreleases/monetary{case.day}a.htm"
        try:
            # Select the active revision first. Asking for the pinned hash here
            # would silently revive an old statement after a correction.
            version = archive.as_of(uri, cutoff)
        except SourceAvailabilityError as exc:
            if str(exc) != "no matching FOMC statement version available at cutoff":
                raise
            continue
        if version.revision != 1 or version.version_id != case.digest:
            raise ValueError("active revision is not the frozen original")
        if len(version.raw_body) > evaluation.frozen.MAX_BYTES:
            raise ValueError("statement exceeds probe limit")
        published = datetime.strptime(case.day, "%Y%m%d").replace(
            hour=14, tzinfo=ZoneInfo("America/New_York")
        )
        if version.published_at != as_utc(published):
            raise ValueError("unexpected publication time")
        visible.append((case, version))
    return visible


def failure_cases(archive: FomcArchive, cutoff: datetime) -> dict:
    """Return visible known cases. Absent and not-yet-visible sources are indistinguishable.

    Incomplete coverage never lists unavailable documents. A visible but
    inconsistent or superseded evaluation input invalidates the query.
    """
    cutoff = as_utc(cutoff)
    source = Path(evaluation.frozen.__file__).read_bytes().replace(b"\r\n", b"\n")
    if sha256(source).hexdigest() != evaluation.BASELINE:
        raise ValueError("frozen baseline changed")
    visible = _visible(archive, cutoff)
    documents = [_document(archive, version, case, cutoff) for case, version in visible]
    # An old citation can still resolve after a correction. Check the whole
    # selection again in case one document changed while we read another.
    if visible != _visible(archive, cutoff):
        raise ValueError("active revision changed during retrieval")
    coverage = "partial" if documents else "none_visible"
    if len(documents) == len(evaluation.COHORT):
        coverage = "complete"
    return {
        "scope": "retrospective-frozen-cohort",
        "baseline": evaluation.BASELINE,
        "cutoff": cutoff.isoformat(),
        "coverage": coverage,
        "documents": documents,
    }
