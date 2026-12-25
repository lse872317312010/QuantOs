"""Operator CLI for the local QuantOs analytical catalog."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

import duckdb

from .catalog import AnalyticalCatalog
from .health import catalog_health
from .models import DataQualityState


def _json_default(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _parse_as_of(raw: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected an ISO 8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise argparse.ArgumentTypeError("must include a timezone")
    try:
        return parsed.astimezone(UTC)
    except OverflowError as exc:
        raise argparse.ArgumentTypeError("outside the UTC datetime range") from exc


def _identifier(raw: str) -> str:
    if not raw.strip():
        raise argparse.ArgumentTypeError("expected a nonblank identifier")
    return raw


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Inspect the QuantOs analytical data catalog")
    parser.add_argument("--catalog", default="data/quantos.duckdb")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("sources", help="List registered data sources")
    subparsers.add_parser("instruments", help="List registered instruments")
    health_parser = subparsers.add_parser("health", help="Assess registered source freshness")
    health_parser.add_argument("--as-of", type=_parse_as_of)
    health_parser.add_argument(
        "--instrument", type=_identifier, action="append",
        help="Require freshness for one exact instrument_id",
    )
    health_parser.add_argument(
        "--source", type=_identifier, action="append",
        help="Require this source ID (repeat for each expected source)",
    )
    return parser


def main() -> None:
    parser = _parser()
    args = parser.parse_args()
    if args.command == "health":
        if args.instrument and len(args.instrument) > 1:
            parser.error("specify --instrument only once")
        instrument_id = args.instrument[0] if args.instrument else None
        try:
            catalog = AnalyticalCatalog(args.catalog, read_only=True)
            reports = catalog_health(
                catalog, as_of=args.as_of or datetime.now(UTC), instrument_id=instrument_id,
                source_ids=tuple(args.source) if args.source else None,
            )
        except (duckdb.Error, OSError, ValueError) as exc:
            parser.exit(1, f"cannot read catalog health ({type(exc).__name__})\n")
        payload = [asdict(report) for report in reports]
        print(json.dumps(payload, indent=2, default=_json_default, sort_keys=True))
        if not reports:
            parser.exit(1, "catalog has no registered sources\n")
        if (args.instrument or args.source) and any(
            report.state != DataQualityState.HEALTHY for report in reports
        ):
            parser.exit(1)
        return

    catalog = AnalyticalCatalog(args.catalog)
    if args.command == "sources":
        payload = [asdict(source) for source in catalog.list_sources()]
    else:
        payload = [asdict(instrument) for instrument in catalog.list_instruments()]
    print(json.dumps(payload, indent=2, default=_json_default, sort_keys=True))


if __name__ == "__main__":
    main()
