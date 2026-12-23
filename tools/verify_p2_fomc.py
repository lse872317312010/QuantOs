"""Rebuild the cited dissent example from the approved P1 body in a fresh local archive."""

import json
import sys
from pathlib import Path
from stat import S_ISREG
from tempfile import TemporaryDirectory

from probe_p2_dissent import retrieve
from probe_p2_graphiti import TICK, URI, load_inputs
from probe_p2_vote_groups import CitedRollCall, cited_roll_call
from review_p1 import _Parser as _PrivateParser
from verify_p1_fomc import _review

from quantos.data import AnalyticalCatalog
from quantos.data.catalog import SourceAvailabilityError
from quantos.data.fomc import FomcArchive, StatementVersion
from quantos.evidence.fomc import FomcStatementEvidenceProvider


def _checked_citations(
    source: FomcArchive, version: StatementVersion, rows: list[dict], roll: CitedRollCall
) -> tuple[dict[str, str], str, int]:
    # P1 resolves each exact link and checks the archived text and clocks.
    # The ID alone does not bind receipt time or the contextual role.
    paragraphs = _review(source, version)
    if sorted(p["number"] for p in paragraphs) != [1, 2, 5]:
        raise ValueError("expected three distinct P1 citations")
    checked = {p["number"]: p for p in paragraphs}
    citations = {}
    families = set()
    for number, row in enumerate(rows, 1):
        link = FomcStatementEvidenceProvider(source, URI, number).evidence_link(
            version.available_at
        )
        families.add(link.source_family)
        if (
            link.evidence_id != row["id"]
            or link.content_sha256 != version.version_id
            or link.source_family != version.source_family
            or link.available_at != version.available_at
            or (number in checked and link.evidence_id != checked[number]["evidenceId"])
            or (number == 1 and (roll.tally is None or link != roll.tally.link))
            or (number == 5 and link != roll.vote.link)
        ):
            raise ValueError("inconsistent paragraph citation")
        if number in checked:
            citations[str(number)] = link.evidence_id
    return citations, checked[5]["text"], len(families)


def _project(source: FomcArchive, version: StatementVersion) -> tuple[dict, dict]:
    at = version.available_at
    for read in (lambda t: retrieve(source, t), lambda t: cited_roll_call(source, URI, t)):
        try:
            read(at - TICK)
        except SourceAvailabilityError as error:
            if not str(error).startswith("no matching FOMC statement version"):
                raise
        else:
            raise ValueError("retrieval succeeded before availability")

    frame = retrieve(source, at)
    roll = cited_roll_call(source, URI, at)
    if (
        frame["status"] != "dissent-candidate"
        or frame["version"] != version.version_id
        or frame["cutoff"] != at.isoformat()
        or frame["available"] != at.isoformat()
        or frame["extraction"] != version.extraction_version
        or roll is None
        or roll.count_status != "dissent-count-only-match"
        or roll.supporters is not None
        or roll.absent is not None
        or roll.tally is None
        or roll.tally.paragraph != 1
        or roll.vote.paragraph != 5
        or len(roll.vote.groups) != 1
    ):
        raise ValueError("unexpected revision, attribution or roll call")

    # The approved copy has five paragraphs. Nearby economic language is not a motive.
    rows = frame["rows"]
    tally = roll.tally
    if (
        [r["paragraph"] for r in rows] != [1, 2, 3, 4, 5]
        or (tally.votes_for, tally.votes_against) != (10, 2)
        or [r["signals"] for r in rows]
        != [
            {"tally": [tally.votes_for, tally.votes_against]},
            {"decision": "maintain"},
            {},
            {},
            {"preference": "raise", "statedReason": None},
        ]
    ):
        raise ValueError("candidate signals differ from the fixed example")

    citations, text, family_count = _checked_citations(source, version, rows, roll)
    (group,) = roll.vote.groups
    start, end = group.span
    clause = " and ".join(group.voters) + ", who preferred to " + group.preference
    if (
        len(group.voters) != tally.votes_against
        or start != len("Voting against the monetary policy action were ")
        or end != len(text) - 1
        or text[start:end] != clause
        or not group.preference.startswith("raise ")
    ):
        raise ValueError("dissent does not match its cited passage")

    # Compare the entire retrieval on rebuild, but never export free text or names.
    return frame, {
        "source_families": family_count,
        "citations": citations,
        "release_vote": {"for": tally.votes_for, "against": tally.votes_against},
        "decision": rows[1]["signals"]["decision"],
        "alternative": rows[4]["signals"]["preference"],
        "count_status": roll.count_status,
        "named_dissenters": len(group.voters),
        "dissent_span": [start, end],
        "named_supporters": roll.supporters,
        "absent": roll.absent,
        "stated_reason": rows[4]["signals"]["statedReason"],
    }


def verify(path: Path) -> dict:
    if not S_ISREG(path.stat().st_mode):
        raise ValueError("expected a regular body file")
    with TemporaryDirectory() as folder:
        db = Path(folder) / "example.duckdb"
        source = FomcArchive(AnalyticalCatalog(db))
        # Only the bounded local loader is used. It pins the P1 bytes and takes a new clock.
        versions, _ = load_inputs(source, path)
        (version,) = versions
        frame, report = _project(source, version)
        rebuilt = _project(FomcArchive(AnalyticalCatalog(db)), version)
        if (frame, report) != rebuilt:
            raise ValueError("retrieval changed after reopening")
    return {
        "scope": "p2-fomc-development-copy",
        "source": URI,
        "attribution": version.attribution,
        "clock": "temporary_archive_this_run",
        "version": version.version_id,
        "extraction": version.extraction_version,
        "published_at": version.published_at.isoformat(),
        "first_seen_at": version.first_seen_at.isoformat(),
        "recorded_at": version.recorded_at.isoformat(),
        "available_at": version.available_at.isoformat(),
        "before_first_blocked": True,
        "rebuild_equal": True,
        **report,
    }


def main(argv=None) -> int:
    parser = _PrivateParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--body",
        type=Path,
        required=True,
        action="append",
        metavar="PATH",
        help="saved 1,182-byte P1 statement body, not the full HTML page",
    )
    args = parser.parse_args(argv)
    if len(args.body) != 1:
        parser.error("expected one saved P1 body")
    try:
        result = verify(args.body[0])
    except Exception as exc:  # noqa: BLE001 - never echo source text or private paths
        print(f"Verification failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
