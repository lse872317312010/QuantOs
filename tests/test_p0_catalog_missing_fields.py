"""Source schema and payload faults must fail closed through the analyst journal."""

import json
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import pytest

from quantos.contracts import DecisionState, Evidence, EvidenceDomain
from quantos.data import (
    AnalyticalCatalog,
    DataQualityState,
    DataSource,
    SnapshotBuilder,
    SnapshotSourceQuery,
    catalog_health,
)
from quantos.data.catalog import SourceAvailabilityError
from quantos.decision import DecisionJournal, RuleBasedDecisionSynthesizer
from quantos.evidence import DataQualityEvidenceProvider, EvidenceEngine
from quantos.risk import DataQualityRiskProvider, RiskEngine
from quantos.workspace import AnalystReviewEngine


def _reject_constant(token: str) -> None:
    raise ValueError(f"nonstandard JSON constant: {token}")


def _damage_parquet(path: Path, damage: str) -> bytes:
    original = path.read_bytes()
    if damage == "truncated":
        path.write_bytes(original[:-8])
        return original
    if damage == "event-page":
        with duckdb.connect() as con:
            offset = con.execute(
                "SELECT data_page_offset FROM parquet_metadata(?) "
                "WHERE path_in_schema = 'ts_event'", [str(path)]
            ).fetchone()[0]
    else:
        # The final eight bytes contain the metadata length and magic.
        offset = len(original) - 8 - int.from_bytes(original[-8:-4], "little")
    with path.open("r+b") as stream:
        stream.seek(offset)
        stream.write(bytes(8))
    if damage == "event-page":
        # Only the data read should fail, not the initial schema inspection.
        with duckdb.connect() as con:
            con.execute("DESCRIBE SELECT * FROM read_parquet(?)", [str(path)]).fetchall()
    return original


@pytest.mark.parametrize(
    ("missing", "bad_value", "damage"),
    [
        ("bid", None, None),
        ("instrument_id", None, None),
        (None, "NULL", None),
        (None, "'NaN'", None),
        (None, "'Infinity'", None),
        (None, "'-Infinity'", None),
        (None, None, "event-page"),
        (None, None, "footer"),
        (None, None, "truncated"),
    ],
    ids=[
        "missing-bid", "missing-id", "null", "nan", "positive-inf", "negative-inf",
        "event-page", "footer", "truncated",
    ],
)
def test_source_fault_is_unavailable_without_erasing_other_sources(
    tmp_path, missing, bad_value, damage,
):
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    cutoff = datetime(2026, 11, 25, 10, tzinfo=UTC)
    fields = {
        "ts_event": "TIMESTAMPTZ '2026-11-25 10:00:00+00' AS ts_event",
        "ts_received": "TIMESTAMPTZ '2026-11-25 10:00:00+00' AS ts_received",
        "instrument_id": "'X.BINANCE' AS instrument_id",
        "bid": "99.0 AS bid",
    }
    for source_id in ("broken", "good"):
        parquet = tmp_path / f"{source_id}.parquet"
        projection = ", ".join(
            f"CAST({bad_value} AS DOUBLE) AS bid"
            if source_id == "broken" and name == "bid" and bad_value is not None
            else expr
            for name, expr in fields.items()
            if source_id == "good" or name != missing
        )
        with duckdb.connect() as con:
            con.execute(f"COPY (SELECT {projection}) TO ? (FORMAT PARQUET)", [str(parquet)])
        if source_id == "broken" and damage:
            original = _damage_parquet(parquet, damage)
        catalog.register_source(
            DataSource(source_id, "fixture", "quotes", "market", expected_interval_s=1),
            parquet_path=parquet,
        )

    if damage:
        reports = {r.source_id: r for r in catalog_health(catalog, as_of=cutoff)}
        assert reports["broken"].state is DataQualityState.UNAVAILABLE
        assert reports["good"].state is DataQualityState.HEALTHY
        assert str(tmp_path) not in reports["broken"].issues[0]

    if missing is not None or damage:
        with pytest.raises(SourceAvailabilityError, match=missing or "Parquet"):
            catalog.query_as_of(
                "broken",
                as_of=cutoff,
                timestamp_column="ts_event",
                instrument_column="instrument_id",
                instrument_id="X.BINANCE",
                columns=("bid",),
            )

    snapshot = SnapshotBuilder(catalog).build(
        "X.BINANCE",
        as_of=cutoff,
        sources=(
            SnapshotSourceQuery("broken", "ts_event", "instrument_id", ("bid",), "broken_"),
            SnapshotSourceQuery("good", "ts_event", "instrument_id", ("bid",), "good_"),
        ),
    )
    assert snapshot.values == {"good_bid": 99.0}
    assert snapshot.source_ids == ("good",)
    by_source = {report.source_id: report for report in snapshot.quality}
    assert by_source["broken"].state is DataQualityState.UNAVAILABLE
    assert by_source["broken"].freshness_s is None
    expected_issue = "Parquet" if damage else (missing or "bid")
    assert expected_issue in by_source["broken"].issues[0]
    assert by_source["good"].state is DataQualityState.HEALTHY

    class StrongSignal:
        name = "synthetic-positive-signal"

        def collect_evidence(self, *, instrument, as_of, context):
            return (
                Evidence(
                    domain=EvidenceDomain.STRATEGY,
                    source=self.name,
                    summary=f"{instrument} synthetic positive signal",
                    observed_at=as_of,
                    confidence=1.0,
                    directional_score=1.0,
                ),
            )

    journal = DecisionJournal(tmp_path / "review.jsonl")
    engine = AnalystReviewEngine(
        evidence_engine=EvidenceEngine((DataQualityEvidenceProvider(), StrongSignal())),
        risk_engine=RiskEngine((DataQualityRiskProvider(),)),
        synthesizer=RuleBasedDecisionSynthesizer(),
        journal=journal,
    )
    review = engine.review(
        instruments=("X.BINANCE",),
        as_of=cutoff,
        context_by_instrument={"X.BINANCE": {"snapshot": snapshot}},
    )
    candidate = review.snapshot.candidates[0]
    assert candidate.state is DecisionState.BLOCKED
    assert candidate.priority_score == 0
    assert "critical data source unavailable or unusable" in candidate.risk.blockers
    assert {item.source: item.confidence for item in candidate.evidence} == {
        "broken": 0.0,
        "good": 1.0,
        "synthetic-positive-signal": 1.0,
    }
    assert journal.entries()[0]["candidates"][0]["state"] == "BLOCKED"

    # Positive control: the same signal and healthy source must remain reviewable.
    healthy = SnapshotBuilder(catalog).build(
        "X.BINANCE",
        as_of=cutoff,
        sources=(SnapshotSourceQuery("good", "ts_event", "instrument_id", ("bid",)),),
    )
    control = engine.review(
        instruments=("X.BINANCE",),
        as_of=cutoff,
        context_by_instrument={"X.BINANCE": {"snapshot": healthy}},
    )
    assert control.snapshot.candidates[0].state is DecisionState.CANDIDATE
    assert not control.snapshot.candidates[0].risk.blockers
    assert journal.entries()[-1]["candidates"][0]["state"] == "CANDIDATE"

    entries = tuple(
        json.loads(line, parse_constant=_reject_constant)
        for line in journal.path.read_text(encoding="utf-8").splitlines()
    )
    assert entries == journal.entries()
    blocked_entry, control_entry = (entry["candidates"][0] for entry in entries)
    assert blocked_entry["priority_score"] == 0
    assert blocked_entry["risk"]["blockers"] == list(candidate.risk.blockers)
    assert control_entry["risk"]["blockers"] == []

    if damage:
        (tmp_path / "broken.parquet").write_bytes(original)
        restored = catalog_health(AnalyticalCatalog(catalog.path), as_of=cutoff)
        assert {r.source_id: r.state for r in restored} == {
            "broken": DataQualityState.HEALTHY,
            "good": DataQualityState.HEALTHY,
        }
        assert journal.entries()[0]["candidates"][0]["state"] == "BLOCKED"


@pytest.mark.parametrize(
    "error",
    [
        duckdb.InterruptException("interrupted"),
        duckdb.OutOfMemoryException("out of memory"),
        duckdb.BinderException("invalid query"),
        duckdb.Error("unclassified engine error"),
    ],
)
def test_unrelated_engine_failures_are_not_reported_as_missing_data(error):
    from quantos.data.catalog import _parquet_read

    with pytest.raises(type(error)) as caught, _parquet_read("fixture", "read"):
        raise error
    assert caught.value is error
