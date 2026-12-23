"""Recheck the approved FOMC body and four known examples offline. No stage acceptance."""

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from stat import S_ISREG
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import evaluate_p2_dissent as evaluation
import p2_review_controls as controls
import verify_p1_fomc as statement
import verify_p2_fomc as single
from p2_failure_cases import failure_cases
from p2_policy import policy_positions

from quantos.data import AnalyticalCatalog
from quantos.data.catalog import SourceAvailabilityError
from quantos.data.fomc import ATTRIBUTION, LICENSE_URI, FomcArchive, StatementVersion
from quantos.time import as_utc

ZIP_BYTES = 7332
ZIP_SHA = "0c2ad53ba32636c30a967afc60016166d009547d43642252d5d16658c17e9f78"
RETAINED_COMMIT = "285e19ab1f4845288da3e5309607b40243dc5e4c"
SCOPE = "p2-offline-retrospective-only"


def _check_clocks(start: datetime, versions: list[StatementVersion]) -> None:
    end = datetime.now(UTC)
    for v in versions:
        if not start <= v.first_seen_at <= v.recorded_at == v.available_at <= end:
            raise ValueError("receipt clock outside this replay")
        start = v.recorded_at


def _options(archive: FomcArchive, version: StatementVersion) -> dict:
    """Run without annotations, checking the knowledge boundary in both directions."""
    uri, at = version.canonical_uri, version.available_at
    try:
        policy_positions(archive, uri, at - single.TICK)
    except SourceAvailabilityError as exc:
        if not str(exc).startswith("no matching FOMC statement version"):
            raise
    else:
        raise ValueError("policy comparison available too early")
    return policy_positions(archive, uri, at)


def _single_projection(archive, version):
    frame, summary = single._project(archive, version)
    policy = _options(archive, version)
    controls.check_policy(archive, version, policy, controls.P1, 2, 5, "dissent-count-only-match")
    refs = policy["references"]
    controls.check_fields(
        summary,
        {
            "source_families": 1,
            "citations": {str(n): refs[n - 1]["id"] for n in (1, 2, 5)},
            "release_vote": {"for": 10, "against": 2},
            "decision": "maintain",
            "alternative": "raise",
            "count_status": policy["count_status"],
            "named_dissenters": 2,
            "dissent_span": policy["positions"][1]["span"],
            "named_supporters": None,
            "absent": None,
            "stated_reason": None,
        },
    )
    return frame, {**summary, "policy": policy}


def _body(data: bytes, root: Path) -> dict:
    db = root / "single.duckdb"
    archive = FomcArchive(AnalyticalCatalog(db))
    start = datetime.now(UTC)
    version = archive.record(
        statement.URI, data, published_at=statement.PUBLISHED, first_seen_at=datetime.now(UTC)
    )
    _check_clocks(start, [version])
    # Checks both retrievals at T-1 microsecond and T, including the exact P1 links.
    frame, report = _single_projection(archive, version)
    if (frame, report) != _single_projection(FomcArchive(AnalyticalCatalog(db)), version):
        raise ValueError("single projection changed on replay")
    return {
        "source": version.canonical_uri,
        "attribution": version.attribution,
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


def _member(bundle: ZipFile, name: str, limit: int) -> bytes:
    size = bundle.getinfo(name).file_size
    if size > limit:
        raise ValueError("member too large")
    with bundle.open(name) as source:
        data = source.read(limit + 1)
    if len(data) != size:
        raise ValueError("wrong member length")
    return data


def _inputs(data: bytes, root: Path) -> dict:
    names = [f"{case.day}.html" for case in evaluation.COHORT]
    with ZipFile(BytesIO(data)) as bundle:
        if sorted(bundle.namelist()) != sorted(["README.txt", "evidence.json", *names]):
            raise ValueError("unexpected or duplicate member")
        saved = json.loads(_member(bundle, "evidence.json", 10_000))
        if (saved["source"], saved["terms"], saved["commit"]) != (
            ATTRIBUTION,
            LICENSE_URI,
            RETAINED_COMMIT,
        ):
            raise ValueError("unexpected source")
        for case, name, page in zip(evaluation.COHORT, names, saved["pages"], strict=True):
            body = _member(bundle, name, evaluation.frozen.MAX_BYTES)
            if (
                page["day"] != case.day
                or not 0 <= page["start"] < page["end"] <= page["bytes"]
                or page["end"] - page["start"] != len(body)
                or sha256(body).hexdigest() != case.digest
            ):
                raise ValueError("unexpected statement")
            (root / name).write_bytes(body)
    return saved


def _project(archive: FomcArchive, versions: list[StatementVersion]) -> dict:
    cutoffs = []

    def query(at: datetime, coverage: str) -> dict:
        cases = failure_cases(archive, at)
        expected = [v.version_id for v in versions if v.available_at <= at]
        if (
            set(cases) != {"scope", "baseline", "cutoff", "coverage", "documents"}
            or cases["scope"] != "retrospective-frozen-cohort"
            or cases["baseline"] != evaluation.BASELINE
            or cases["coverage"] != coverage
            or cases["cutoff"] != at.isoformat()
            or [doc["version"] for doc in cases["documents"]] != expected
        ):
            raise ValueError("incorrect as-of selection")
        days = [d["day"] for d in cases["documents"]]
        cutoffs.append({"cutoff": at.isoformat(), "coverage": coverage, "days": days})
        return cases

    first, last = versions[0].available_at, versions[-1].available_at
    query(first - single.TICK, "none_visible")
    partial = query(first, "partial")["documents"]
    cases = query(last, "complete")
    if partial != [d for d in cases["documents"] if d["available_at"] == first.isoformat()]:
        raise ValueError("first visible documents changed")
    rows = [evaluation.project(archive, v) for v in versions]
    policies = [_options(archive, v) for v in versions]
    # Check only after retrieval. Agreement between two users of the same
    # preference parser would miss a shared sign, magnitude or span error.
    for case, v, policy, doc, frozen_rows in zip(
        evaluation.COHORT, versions, policies, cases["documents"], rows, strict=True
    ):
        (vote,) = case.against
        controls.check_policy(
            archive, v, policy, controls.COHORT[case.day], case.decision[0], vote, "insufficient"
        )
        controls.check_failure(case, frozen_rows, policy, doc)
    return {
        "policies": policies,
        "rows": rows,
        "metrics": evaluation.score(rows, evaluation.COHORT),
        "decision_matches": sum(d["decision"]["matched"] for d in cases["documents"]),
        "cutoffs": cutoffs,
        "failure_cases": cases,
    }


def _compare(saved: dict, versions: list[StatementVersion], current: dict) -> list[dict]:
    """Compare all frozen fields except the receipt clocks, which belong to distinct runs."""
    old = saved["report"]
    if (
        old["mode"] != "retrospective-local-copy"
        or old["baseline"] != evaluation.BASELINE
        or old["beforeFirstBlocked"] is not True
        or old["replayEqual"] is not True
        or old["metrics"] != current["metrics"]
        or old["decisionMatches"] != current["decision_matches"]
    ):
        raise ValueError("frozen evaluation mismatch")
    retained = []
    for case, version, page, doc, rows, failure in zip(
        evaluation.COHORT,
        versions,
        saved["pages"],
        old["documents"],
        current["rows"],
        current["failure_cases"]["documents"],
        strict=True,
    ):
        keys = ("seen", "recorded", "available")
        received, seen, recorded, available = (
            as_utc(datetime.fromisoformat(s)) for s in (page["received"], *(doc[k] for k in keys))
        )
        if not (
            version.published_at <= received <= seen <= recorded == available
            and available < version.first_seen_at
        ):
            raise ValueError("inconsistent retained clocks")
        clocks = {
            "seen": seen.isoformat(),
            "recorded": recorded.isoformat(),
            "available": available.isoformat(),
        }
        if doc != {
            "uri": version.canonical_uri,
            "sha256": version.version_id,
            "published": version.published_at.isoformat(),
            "extraction": version.extraction_version,
            "expectedAgainst": list(case.against),
            "expectedDecision": list(case.decision),
            "decisionMatch": failure["decision"]["matched"],
            "rows": rows,
            **clocks,
        }:
            raise ValueError("frozen paragraph or metadata mismatch")
        retained.append({"day": case.day, "received": received.isoformat(), **clocks})
    return retained


def _cohort(data: bytes, root: Path) -> dict:
    saved = _inputs(data, root)
    db = root / "cohort.duckdb"
    archive = FomcArchive(AnalyticalCatalog(db))
    start = datetime.now(UTC)
    versions = [evaluation.ingest(archive, root, case) for case in evaluation.COHORT]
    _check_clocks(start, versions)
    result = _project(archive, versions)
    if result != _project(FomcArchive(AnalyticalCatalog(db)), versions):
        raise ValueError("cohort projection changed on replay")
    clocks = _compare(saved, versions, result)
    return {
        "zip_sha256": ZIP_SHA,
        "retained_commit": RETAINED_COMMIT,
        "retained_clocks": clocks,
        "retained_rows_equal": True,
        "rebuild_equal": True,
        "paragraphs": sum(map(len, result.pop("rows"))),
        **result,
    }


def _check(path: Path | None, size: int, digest: str, check) -> dict:
    if path is None:
        return {"status": "not_provided"}
    try:
        try:
            info = path.lstat()
        except FileNotFoundError:
            return {"status": "missing"}
        if not S_ISREG(info.st_mode) or info.st_size != size:
            raise ValueError("expected a regular file of the approved length")
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
        )
        with os.fdopen(os.open(path, flags), "rb") as source:
            if not os.path.samestat(info, os.fstat(source.fileno())):
                raise ValueError("file replaced")
            data = source.read(size + 1)
        if len(data) != size or sha256(data).hexdigest() != digest:
            raise ValueError("unexpected input")
        with TemporaryDirectory() as root:
            return {
                "status": "verified",
                "clock": "temporary_archive_this_run",
                **check(data, Path(root)),
            }
    except OSError:
        return {"status": "failed", "error": "read_or_storage"}
    except Exception:  # noqa: BLE001 - isolate inputs and redact paths, source text and diagnostics
        return {"status": "failed", "error": "verification_failed"}


def review(*, body: Path | None = None, cohort: Path | None = None) -> dict:
    fragment = _check(body, statement.BODY_BYTES, statement.BODY_SHA, _body)
    batch = _check(cohort, ZIP_BYTES, ZIP_SHA, _cohort)
    statuses = {fragment["status"], batch["status"]}
    return {
        "scope": SCOPE,
        "manual_review_required": True,
        "exit_code": 1 if "failed" in statuses else 0 if statuses == {"verified"} else 2,
        "body": fragment,
        "cohort": batch,
    }


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError("invalid arguments")


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = _Parser(description=__doc__, allow_abbrev=False, add_help=argv in (["-h"], ["--help"]))
    parser.add_argument("--body", action="append", default=[], metavar="PATH")
    parser.add_argument("--cohort", action="append", default=[], metavar="PATH")
    try:
        args = parser.parse_args(argv)
        if (
            len(args.body) > 1
            or len(args.cohort) > 1
            or any(not p.strip() for p in (*args.body, *args.cohort))
        ):
            raise ValueError("invalid inputs")
    except ValueError:
        result = {"scope": SCOPE, "exit_code": 1, "error": "invalid_arguments"}
    else:
        result = review(
            body=Path(args.body[0]) if args.body else None,
            cohort=Path(args.cohort[0]) if args.cohort else None,
        )
    print(json.dumps(result, indent=2, allow_nan=False))
    return result["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
