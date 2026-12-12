"""Retrospective paragraph evaluation on four pinned local FOMC body fragments."""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

import probe_p2_dissent as frozen

from quantos.data import AnalyticalCatalog
from quantos.data.catalog import SourceAvailabilityError
from quantos.data.fomc import FomcArchive, StatementVersion, _paragraphs
from quantos.evidence.fomc import FomcStatementEvidenceProvider

BASELINE = "be370e2b892c0fbb78878999d459034a8a881eb45cd25108f46d14438c0e54ae"


@dataclass(frozen=True)
class Case:
    day: str
    digest: str
    count: int
    against: tuple[int, ...]
    decision: tuple[int, str]


# Annotations are consumed only after retrieval. Never use them to select paragraphs.
COHORT = (
    Case(
        "20250730",
        "cc63f5b45592f32ca525497386fd5dce7051308eafc240b60f28a5d69767971b",
        5,
        (5,),
        (3, "maintain"),
    ),
    Case(
        "20250917",
        "ea5f0be770a2cc0acf332b7c50f850685f2cde4368b923300f5777f7a5cd46b8",
        5,
        (5,),
        (3, "lower"),
    ),
    Case(
        "20251029",
        "1b3ab848770b9cd03e7bf7350f67e2bed72f7b1c8adcb9f6a764b0f880ba66d9",
        5,
        (5,),
        (3, "lower"),
    ),
    Case(
        "20251210",
        "8ac78bc16c463a77dfdb42fe81968364faad9b2ff74bce8a12823a495f20b277",
        6,
        (6,),
        (3, "lower"),
    ),
)


def ingest(archive: FomcArchive, folder: Path, case: Case) -> StatementVersion:
    with (folder / f"{case.day}.html").open("rb") as source:
        body = source.read(frozen.MAX_BYTES + 1)
    if len(body) > frozen.MAX_BYTES or sha256(body).hexdigest() != case.digest:
        raise ValueError(f"{case.day}: unexpected statement body")
    published = datetime.strptime(case.day, "%Y%m%d").replace(
        hour=14, tzinfo=ZoneInfo("America/New_York")
    )
    return archive.record(
        f"https://www.federalreserve.gov/newsevents/pressreleases/monetary{case.day}a.htm",
        body,
        published_at=published,
        first_seen_at=datetime.now(UTC),
    )


def project(archive: FomcArchive, version: StatementVersion) -> list[dict]:
    uri, cutoff = version.canonical_uri, version.available_at
    try:
        archive.as_of(uri, cutoff - timedelta(microseconds=1))
    except SourceAvailabilityError as error:
        if not str(error).startswith("no matching FOMC statement version"):
            raise
    else:
        raise ValueError("statement visible before first local record")

    active = archive.as_of(uri, cutoff)
    if (
        active.version_id != version.version_id
        or active.extraction_version != "fomc-html-paragraph-v1"
    ):
        raise ValueError("wrong active revision or extraction version")
    paragraphs = _paragraphs(active.raw_body)
    if len(paragraphs) > frozen.MAX_PARAGRAPHS:
        raise ValueError("paragraph limit exceeded")
    rows = []
    for number, text in enumerate(paragraphs, 1):
        link = FomcStatementEvidenceProvider(archive, uri, number).evidence_link(cutoff)
        if link.content_sha256 != active.version_id or link.available_at != cutoff:
            raise ValueError("citation mismatch")
        signals = frozen.signals(text)
        tally = signals.get("tally")
        rows.append(
            {
                "paragraph": number,
                "id": link.evidence_id,
                "keywords": bool(frozen._KEYWORDS.search(text.lower())),
                "structure": (
                    "preference" in signals
                    or "explicitDissent" in signals
                    or (tally is not None and tally[1] > 0)
                ),
                "signals": signals,
            }
        )
    return rows


def score(documents: list[list[dict]], cases: tuple[Case, ...]) -> dict:
    # A paragraph number is local to one statement. One paragraph can name several voters.
    population, expected = set(), set()
    predictions = {"keywords": set(), "structure": set()}
    for rows, case in zip(documents, cases, strict=True):
        numbers = [row["paragraph"] for row in rows]
        if (
            numbers != list(range(1, case.count + 1))
            or not set(case.against).issubset(numbers)
            or case.decision[0] not in numbers
        ):
            raise ValueError(f"{case.day}: incomplete or inconsistent paragraph set")
        expected.update((case.day, n) for n in case.against)
        for row in rows:
            key = (case.day, row["paragraph"])
            if key in population:
                raise ValueError("duplicate statement")
            population.add(key)
            for method, hits in predictions.items():
                if row[method]:
                    hits.add(key)
    totals = {}
    for method, hits in predictions.items():
        tp = len(hits & expected)
        totals[method] = {
            "tp": tp,
            "fp": len(hits - expected),
            "fn": len(expected - hits),
            "tn": len(population - hits - expected),
            "precision": tp / len(hits) if hits else None,
            "recall": tp / len(expected) if expected else None,
        }
    return totals


def run(folder: Path) -> dict:
    source = Path(frozen.__file__).read_bytes().replace(b"\r\n", b"\n")
    if sha256(source).hexdigest() != BASELINE:
        raise ValueError("baseline changed; use the frozen probe")
    with TemporaryDirectory() as tmp:
        catalog = AnalyticalCatalog(Path(tmp) / "cohort.duckdb")
        archive = FomcArchive(catalog)
        versions = [ingest(archive, folder, case) for case in COHORT]
        rows = [project(archive, version) for version in versions]
        reopened = FomcArchive(catalog)
        if rows != [project(reopened, version) for version in versions]:
            raise ValueError("projection changed on replay")
        metrics = score(rows, COHORT)
        documents = []
        for case, version, result in zip(COHORT, versions, rows, strict=True):
            decisions = [
                (r["paragraph"], r["signals"]["decision"])
                for r in result
                if "decision" in r["signals"]
            ]
            documents.append(
                {
                    "uri": version.canonical_uri,
                    "sha256": version.version_id,
                    "published": version.published_at.isoformat(),
                    "seen": version.first_seen_at.isoformat(),
                    "recorded": version.recorded_at.isoformat(),
                    "available": version.available_at.isoformat(),
                    "extraction": version.extraction_version,
                    "expectedAgainst": case.against,
                    "expectedDecision": case.decision,
                    "decisionMatch": decisions == [case.decision],
                    "rows": result,
                }
            )
        return {
            "mode": "retrospective-local-copy",
            "baseline": BASELINE,
            "beforeFirstBlocked": True,
            "replayEqual": True,
            "metrics": metrics,
            "decisionMatches": sum(doc["decisionMatch"] for doc in documents),
            "documents": documents,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, help="directory with YYYYMMDD.html body fragments")
    print(json.dumps(run(parser.parse_args().folder), indent=2))
