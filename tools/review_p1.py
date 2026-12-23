"""Run independent offline P1 checks. The JSON records machine checks only."""

import argparse
import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from platform import python_version
from stat import S_ISREG
from time import perf_counter_ns, process_time_ns

import duckdb
import verify_p1_fomc
import verify_p1_pair
import verify_p1_stream


def _originals(folder: Path, *, check_page: bool) -> dict:
    code, attempt = verify_p1_pair.measured_replay(folder, check_page=check_page)
    if code:
        error = attempt["error"]
        if error["type"] == "MissingOriginals":
            names = ("statements.duckdb", "live_snapshot.csv", "statement.html")
            return {"status": "missing", "missing": [n for n in names if n in error["missing"]]}
        return {"status": "failed", "error": "mismatch" if code == 2 else "read_or_database"}
    result = attempt["result"]
    statement = result["statement"]
    market = result["market"]
    return {
        "status": "verified",
        "as_of": result["as_of"],
        "body_sha256": statement["version"],
        "paragraphs": list(statement["paragraph_ids"]),
        "page_checked": "source_page" in statement,
        "statement_clocks": {
            key: statement[key]
            for key in ("published_at", "first_seen_at", "recorded_at", "available_at")
        },
        "market": {
            key: market[key]
            for key in ("csv_sha256", "capture", "capture_sequence", "fixed_input_after_30s")
        },
    }


def _require_file(path: Path) -> None:
    # A FIFO or device could stall all subsequent checks or return an endless stream.
    if not S_ISREG(path.stat().st_mode):
        raise ValueError("expected a regular file")


def _body(path: Path) -> dict:
    _require_file(path)
    result = verify_p1_fomc.verify(path.read_bytes())
    return {
        "status": "verified",
        "clock": "temporary_archive_this_run",
        "body_sha256": result["bodySha256"],
        "paragraphs": [p["number"] for p in result["paragraphs"]],
    }


def _stream(path: Path) -> dict:
    _require_file(path)
    result = verify_p1_stream.verify(path)
    callbacks = result["callbacks"]
    return {
        "status": "verified",
        "batch": result["batch"],
        "rows": result["rows"],
        "cutoffs": result["cutoffs"],
        "pings": result["pings"],
        "close_after_cleanup": result["close_after_cleanup"],
        "observed_health": result["observed_health"],
        "accepted_callbacks": None
        if callbacks is None
        else {feed: callbacks[feed].get("accepted", 0) for feed in ("book", "reference")},
    }


def _check(path, check, **options):
    if path is None:
        return {"status": "not_provided"}
    try:
        return check(path, **options)
    except FileNotFoundError:
        return {"status": "missing"}
    except (OSError, duckdb.Error):
        return {"status": "failed", "error": "read_or_database"}
    except ValueError:
        return {"status": "failed", "error": "mismatch"}
    except Exception:  # noqa: BLE001 - isolate each input and redact private diagnostics
        return {"status": "failed", "error": "verification_error"}


def _streams(paths) -> dict:
    paths = tuple(paths)
    if not paths:
        return {"status": "not_provided", "inputs": []}
    inputs = []
    seen = set()
    health = Counter()
    for path in paths:
        # Check every manifest before deduplicating by the pinned capture/log identity.
        item = _check(path, _stream) if path is not None else {"status": "missing"}
        if item["status"] == "verified":
            batch = item["batch"]
            if batch in seen:
                item = {"status": "duplicate", "batch": batch}
            else:
                health.update(item["observed_health"])
            seen.add(batch)
        inputs.append(item)
    failed = sum(i["status"] in ("missing", "failed") for i in inputs)
    totals = {key: sum(i.get(key, 0) for i in inputs) for key in ("rows", "cutoffs", "pings")}
    return {
        "status": "failed" if failed else "verified",
        "inputs": inputs,
        "verified_batches": len(seen),
        "duplicates": sum(i["status"] == "duplicate" for i in inputs),
        "failed": failed,
        "totals": totals if seen else None,
        "observed_health": dict(health) if seen else None,
    }


def review(*, originals=None, check_page=False, body=None, streams=()) -> dict:
    checked_at = datetime.now(UTC)
    start = perf_counter_ns()
    cpu = process_time_ns()
    pair = _check(originals, _originals, check_page=check_page)
    fragment = _check(body, _body)
    sessions = _streams(streams)
    code = 0 if pair["status"] == "verified" else 2
    if (
        pair["status"] == "failed"
        or fragment["status"] in ("failed", "missing")
        or sessions["status"] == "failed"
    ):
        code = 1
    return {
        "scope": "p1-offline-review-only",
        "review_started_at_utc": checked_at.isoformat(),
        "exit_code": code,
        "originals": pair,
        "body": fragment,
        "streams": sessions,
        "supplements_replace_originals": False,
        "manual_review_pending": ["facts_against_source", "permissions_and_costs"],
        "elapsed_ns": perf_counter_ns() - start,
        "process_cpu_ns": process_time_ns() - cpu,
        "python_version": python_version(),
        "duckdb_version": duckdb.__version__,
        "unmeasured": ["original_capture", "network", "human_review", "monetary_cost"],
    }


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse can include arbitrary paths in errors for malformed arguments.
        super().error("invalid arguments. See --help for allowed inputs.")


def main(argv=None) -> int:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--originals",
        action="append",
        default=[],
        metavar="DIR",
        help="trusted local #23 originals with the database closed and checkpointed",
    )
    parser.add_argument(
        "--check-page",
        action="store_true",
        help="also check original statement.html (requires --originals)",
    )
    parser.add_argument(
        "--body",
        action="append",
        default=[],
        metavar="PATH",
        help="approved body or saved page, replayed with a new clock",
    )
    parser.add_argument(
        "--stream",
        action="append",
        default=[],
        metavar="ZIP",
        help="saved #62 session, repeat for each ZIP",
    )
    args = parser.parse_args(argv)
    if (
        len(args.originals) > 1
        or len(args.body) > 1
        or (args.check_page and not args.originals)
        or any(not p.strip() for p in (*args.originals, *args.body, *args.stream))
    ):
        parser.error("invalid inputs")
    report = review(
        originals=Path(args.originals[0]) if args.originals else None,
        check_page=args.check_page,
        body=Path(args.body[0]) if args.body else None,
        streams=[Path(path) for path in args.stream],
    )
    print(json.dumps(report, indent=2))
    return report["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
