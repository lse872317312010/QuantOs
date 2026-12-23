"""Independent post-retrieval controls for five already known, digest-pinned releases.

Only the offline reviewer imports these labels. They are never inputs to
detection, ranking, or the frozen evaluator. No model or free-text fields.
"""

import json
import re
from typing import NamedTuple

from quantos.data.fomc import FomcArchive, StatementVersion
from quantos.evidence.fomc import FomcStatementEvidenceProvider


class Reading(NamedTuple):
    change: int
    # Per disclosed group: signed change, people, start and end in the vote paragraph.
    groups: tuple[tuple[int, int, int, int], ...]
    supporters: int | None = None
    absent: int | None = None


# Supplemental regression annotations from the normalized source, not a blind test.
P1 = Reading(0, ((25, 2, 47, 187),))
COHORT = {
    "20250730": Reading(0, ((-25, 2, 263, 415),), 9, 1),
    "20250917": Reading(-25, ((-50, 1, 305, 429),), 11),
    "20251029": Reading(-25, ((-50, 1, 287, 411), (0, 1, 417, 522)), 10),
    "20251210": Reading(-25, ((-50, 1, 267, 391), (0, 2, 397, 525)), 9),
}


def _direction(bps: int) -> str:
    if bps == 0:
        return "maintain"
    return "lower" if bps < 0 else "raise"


def check_fields(actual: dict, expected: dict) -> None:
    """Match the complete public shape, including types. Do not echo failed data."""
    if json.dumps(actual, sort_keys=True, allow_nan=False) != json.dumps(expected, sort_keys=True):
        raise ValueError("unexpected retrospective review fields")


def check_policy(
    archive: FomcArchive,
    version: StatementVersion,
    policy: dict,
    reading: Reading,
    decision: int,
    vote: int,
    count_status: str,
) -> None:
    paragraphs = version.paragraphs()
    refs = []
    background = []
    for n, text in enumerate(paragraphs, 1):
        provider = FomcStatementEvidenceProvider(archive, version.canonical_uri, n)
        ref = {"paragraph": n, "id": provider._link(version).evidence_id}
        refs.append(ref)
        words = set(re.findall(r"\w+", text.casefold()))
        if topics := sorted({"employment", "inflation"} & words):
            background.append({**ref, "topics": topics})

    # Each fixed committee sentence ends at the first period. The vote group
    # offsets are annotated independently of the shared preference parser.
    positions = [
        {
            **refs[decision - 1],
            "span": [0, paragraphs[decision - 1].index(".") + 1],
            "origin": "committee",
            "role": "SUPPORTS",
            "change_bps": reading.change,
        }
    ]
    for change, people, start, end in reading.groups:
        positions.append(
            {
                **refs[vote - 1],
                "origin": "dissent",
                "role": "CONTRADICTS",
                "direction": _direction(change),
                "change_bps": change,
                "voters": people,
                "span": [start, end],
            }
        )
    check_fields(
        policy,
        {
            "scope": "retrospective-rate-options",
            "kind": "INTERPRETATION",
            "uri": version.canonical_uri,
            "version": version.version_id,
            "extraction": version.extraction_version,
            "source_family": version.source_family,
            "citation_kind": "OBSERVATION",
            "citation_role": "CONTEXT",
            "cutoff": version.available_at.isoformat(),
            "published_at": version.published_at.isoformat(),
            "first_seen_at": version.first_seen_at.isoformat(),
            "recorded_at": version.recorded_at.isoformat(),
            "available_at": version.available_at.isoformat(),
            "status": "compared",
            "count_status": count_status,
            "query_bps": reading.change,
            "positions": positions,
            "background": background,
            "stated_reason": None,
            "references": refs,
        },
    )


def check_failure(case, rows: list[dict], policy: dict, failure: dict) -> None:
    """Reconstruct both failure lists from the frozen rows, not from aggregate scores."""
    refs = policy["references"]
    false_positives, misses = [], []
    for row, ref in zip(rows, refs, strict=True):
        if row["id"] != ref["id"] or row["paragraph"] != ref["paragraph"]:
            raise ValueError("frozen citation mismatch")
        if row["keywords"] and row["paragraph"] not in case.against:
            false_positives.append(ref)
        if not row["structure"] and row["paragraph"] in case.against:
            misses.append(ref)
    reading = COHORT[case.day]
    decision, expected = case.decision
    (vote,) = case.against
    groups = [
        {k: item[k] for k in ("change_bps", "direction", "voters", "span")}
        for item in policy["positions"][1:]
    ]
    check_fields(
        failure,
        {
            **{
                k: policy[k]
                for k in (
                    "uri",
                    "version",
                    "extraction",
                    "source_family",
                    "citation_kind",
                    "citation_role",
                    "published_at",
                    "first_seen_at",
                    "recorded_at",
                    "available_at",
                )
            },
            "day": case.day,
            "keyword_false_positives": false_positives,
            "structure_misses": misses,
            "decision": {
                **refs[decision - 1],
                "expected": expected,
                "matched": False,
                "candidates": [],
            },
            "vote": {
                **refs[vote - 1],
                "count_status": "insufficient",
                "named_supporters": reading.supporters,
                "named_dissenters": sum(g["voters"] for g in groups),
                "absent": reading.absent,
                "groups": groups,
                "release_vote": None,
                "stated_reason": None,
            },
        },
    )
