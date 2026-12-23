"""Compare offline Graphiti hits with direct reads of the same temporary FOMC archive."""

import asyncio
import json
import os
import sys
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

try:
    import probe_p2_graphiti as graph
    from probe_p2_vote_groups import check_counts, cited_roll_call
    from review_p1 import _Parser
    from verify_p2_fomc import _project

    from quantos.data import AnalyticalCatalog
    from quantos.data.catalog import SourceAvailabilityError
    from quantos.data.fomc import FomcArchive
    from quantos.evidence.fomc import FomcStatementEvidenceProvider, fomc_timeline
    from quantos.learning import EvidenceRole
except ImportError:
    if __name__ == "__main__":
        sys.exit("QuantOs and pinned DuckDB required. See docs/research/009-graphiti-asof.md")
    raise

# Impossible date, accepted by the adapter's URI grammar. Never a real statement.
FIXTURE = "https://www.federalreserve.gov/newsevents/pressreleases/monetary00000000a.htm"


def _synthetic(archive):
    revisions = []
    for tally in ("9-1", "10-0"):
        body = (
            f"<p>The Committee approved the following statement for release by a {tally} vote.</p>"
            "<p>Voting against the monetary policy action was Alex Example, who preferred to "
            "lower the target range for the federal funds rate by 1/4 percentage point.</p>"
        )
        revisions.append(archive.record(
            FIXTURE, body.encode(), published_at=datetime(2020, 1, 1, tzinfo=UTC),
            first_seen_at=datetime.now(UTC),
            supersedes_version_id=revisions[-1].version_id if revisions else None,
        ))
    if revisions[0].available_at >= revisions[1].available_at:
        raise ValueError("fixture requires two distinct observation times")
    return revisions, [dict.fromkeys((1, 2), EvidenceRole.CONTEXT) for _ in revisions]


def _control(archive, active, cutoff):
    counts = check_counts(archive, FIXTURE, cutoff)
    roll = cited_roll_call(archive, FIXTURE, cutoff)
    conflict = active.supersedes_version_id is not None
    if (
        counts["version"] != active.version_id or counts["uri"] != FIXTURE
        or counts["available"] != active.available_at.isoformat()
        or counts["status"] != ("conflict" if conflict else "dissent-count-only-match")
        or (roll is None) != conflict
        or (roll is not None and roll.count_status != counts["status"])
    ):
        raise ValueError("unexpected revision or roll call")
    (tally,) = counts["tallies"]
    (vote,) = counts["lists"]
    ids = {item["paragraph"]: item["id"] for item in (tally, vote)}
    if roll:
        for n, citation in enumerate((roll.tally, roll.vote), 1):
            provider = FomcStatementEvidenceProvider(archive, FIXTURE, n)
            if (
                not citation or citation.paragraph != n or citation.link.evidence_id != ids[n]
                or citation.link != provider.evidence_link(cutoff, version_id=active.version_id)
            ):
                raise ValueError("roll call citation mismatch")
    return ids, counts["status"], (counts, roll)


def _direct(archive, uri, at, active):
    if active is None:
        try:
            cited_roll_call(archive, uri, at)
        except SourceAvailabilityError as exc:
            if not str(exc).startswith("no matching FOMC statement version"):
                raise
            return [], "unavailable", None
        raise ValueError("premature roll call")
    if archive.as_of(uri, at) != active:
        raise ValueError("archive revision or clocks changed")
    if uri == FIXTURE:
        ids, status, result = _control(archive, active, at)
    else:
        result = _project(archive, active)
        ids = {int(n): key for n, key in result[1]["citations"].items()}
        status = result[1]["count_status"]
    expected = [
        {"id": key, "role": EvidenceRole.CONTEXT.value, "paragraph": n,
         "version": active.version_id, "family": active.source_family}
        for n, key in sorted(ids.items())
    ]
    return expected, status, result


def _timeline(archive, uri, at, due, roles):
    """Check every visible release, including paragraphs outside the graph selection."""
    try:
        view = fomc_timeline(archive, uri, at)
    except SourceAvailabilityError as exc:
        if due or not str(exc).startswith("no matching FOMC statement version"):
            raise
        return None, {}
    if (
        not due or view.as_of != at or view.event_uri != uri
        or view.source_family != due[0].source_family
    ):
        raise ValueError("unexpected timeline at cutoff")
    selected = {}
    for i, (release, v) in enumerate(zip((*view.history, view.active), due, strict=True)):
        if (
            release.version_id != v.version_id or release.revision != v.revision
            or release.supersedes_version_id != v.supersedes_version_id
            or release.extraction_version != v.extraction_version
            or release.valid_at != v.published_at or release.available_at != v.available_at
            or release.superseded_at != (due[i + 1].available_at if i + 1 < len(due) else None)
            or len(release.citations) != len(v.paragraphs())
        ):
            raise ValueError("timeline release mismatch")
        for n, ref in enumerate(release.citations, 1):
            link = ref.link
            if (
                ref.paragraph != n
                or link != FomcStatementEvidenceProvider(archive, uri, n)._link(v)
                or link.first_seen_at != v.first_seen_at or link.recorded_at != v.recorded_at
                or link.published_at != v.published_at or link.available_at != v.available_at
            ):
                raise ValueError("timeline citation mismatch")
            if n in roles[i]:
                selected[link.evidence_id] = (link, n, link.role)
    return view, selected


async def _compare(archive, versions, roles):
    frames = await graph.replay(archive, versions, roles, include_links=True)
    cutoffs = [t for v in versions for t in (v.available_at - graph.TICK, v.available_at)]
    uri = versions[0].canonical_uri
    direct = []
    for frame, at in zip(frames, cutoffs, strict=True):
        due = [v for v in versions if v.available_at <= at]
        for old in due[:-1]:
            if archive.as_of(uri, at, version_id=old.version_id) != old:
                raise ValueError("superseded revision unavailable for exact replay")
        expected, status, result = _direct(archive, uri, at, due[-1] if due else None)
        timeline, selected = _timeline(archive, uri, at, due, roles)
        direct.append((result, timeline))
        if (
            frame.pop("known_links") != selected
            or frame["cutoff"] != at.isoformat() or frame["active"] != expected
            or frame["families"] != int(bool(expected))
            or frame["known"] != sum(map(len, roles[:len(due)]))
            or frame["publishedOnly"] != sum(map(len, roles))
        ):
            raise ValueError("projection disagrees with direct retrieval")
        if uri == FIXTURE:
            for hit in frame["active"]:
                hit["family"] = "synthetic.example"
        frame["history"] = [r.version_id for r in timeline.history] if timeline else []
        frame["count_status"] = status
        frame["roll_available"] = result is not None and result[1] is not None
    return frames, direct


async def verify(path: Path | None):
    if {p: version(p) for p in graph.PACKAGES} != graph.PACKAGES:
        raise ImportError("graph stack version mismatch")
    if path is not None and not path.is_file():
        raise ValueError("expected a regular body file")
    with TemporaryDirectory() as folder:
        db = Path(folder) / "projection.duckdb"
        archive = FomcArchive(AnalyticalCatalog(db))
        versions, roles = _synthetic(archive) if path is None else graph.load_inputs(archive, path)
        first = await _compare(archive, versions, roles)
        rebuilt = await _compare(FomcArchive(AnalyticalCatalog(db)), versions, roles)
        if first != rebuilt:
            raise ValueError("rebuilt projection changed")
    return {
        "mode": "synthetic" if path is None else "approved-copy",
        "packages": graph.PACKAGES, "rebuild_equal": True,
        "clock": "temporary_archive_this_run",
        "versions": [
            {"version": v.version_id, "supersedes": v.supersedes_version_id,
             "published_at": v.published_at.isoformat(),
             "first_seen_at": v.first_seen_at.isoformat(),
             "recorded_at": v.recorded_at.isoformat(), "available_at": v.available_at.isoformat()}
            for v in versions
        ],
        "frames": first[0],
    }


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--body", type=Path, action="append", metavar="PATH")
    modes.add_argument("--synthetic", action="store_true")
    args = parser.parse_args(argv)
    if args.body and len(args.body) != 1:
        parser.error("expected one body")
    try:
        result = asyncio.run(verify(args.body[0] if args.body else None))
    except ImportError:
        print(f"Required graph stack unavailable: {graph.PACKAGES}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - never echo input, graph data or private paths
        print(f"Verification failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    os.environ.update(GRAPHITI_TELEMETRY_ENABLED="false", PYTHON_DOTENV_DISABLED="1")
    raise SystemExit(main())
