"""Analyst review-session orchestration."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from quantos.contracts import (
    DecisionSnapshot,
    DecisionStance,
    DecisionState,
    Evidence,
    RiskAssessment,
)
from quantos.decision import DecisionJournal
from quantos.evidence import EvidenceEngine
from quantos.interfaces import DecisionSynthesizer
from quantos.risk import RiskEngine
from quantos.time import as_utc


@dataclass(frozen=True, slots=True)
class ReviewFailure:
    instrument: str
    stage: str
    provider: str
    error: str


@dataclass(frozen=True, slots=True)
class ReviewSession:
    """One reproducible multi-instrument analyst review."""

    snapshot: DecisionSnapshot
    failures: tuple[ReviewFailure, ...] = ()


def _checked_snapshot(
    snapshot: DecisionSnapshot,
    as_of: datetime,
    evidence: dict[str, tuple[Evidence, ...]],
    risks: dict[str, RiskAssessment],
) -> DecisionSnapshot:
    """Allow ranking and explanation without letting synthesis replace reviewed inputs."""
    if snapshot.as_of != as_of:
        raise ValueError("synthesizer changed the review cutoff")
    if (
        len(snapshot.candidates) != len(risks)
        or {item.instrument for item in snapshot.candidates} != risks.keys()
    ):
        raise ValueError("synthesizer must return one result per reviewed instrument")

    checked = []
    for item in snapshot.candidates:
        inputs, risk = evidence[item.instrument], risks[item.instrument]
        if item.as_of != as_of or item.evidence != inputs or item.risk != risk:
            raise ValueError("synthesizer changed the reviewed evidence, risk or cutoff")
        # The brief displays stance and priority alongside state. Neither may
        # promote a blocked instrument, even with a high evidence score.
        if risk.blockers and (
            item.state is not DecisionState.BLOCKED
            or item.priority_score != 0
            or item.stance in (DecisionStance.FAVOR_LONG, DecisionStance.FAVOR_SHORT)
        ):
            raise ValueError("synthesizer ignored a risk blocker")
        # Retain our copies even if the synthesizer keeps references to its inputs.
        checked.append(replace(item, evidence=inputs, risk=risk))
    return replace(snapshot, candidates=tuple(checked))


class AnalystReviewEngine:
    """Run the evidence -> risk -> synthesis workflow for a watchlist."""

    def __init__(
        self,
        *,
        evidence_engine: EvidenceEngine,
        risk_engine: RiskEngine,
        synthesizer: DecisionSynthesizer,
        journal: DecisionJournal | None = None,
    ) -> None:
        self.evidence_engine = evidence_engine
        self.risk_engine = risk_engine
        self.synthesizer = synthesizer
        self.journal = journal

    def review(
        self,
        *,
        instruments: tuple[str, ...],
        as_of: datetime,
        context_by_instrument: dict[str, dict[str, Any]],
        market_context: dict[str, Any] | None = None,
    ) -> ReviewSession:
        as_of = as_utc(as_of)
        if len(set(instruments)) != len(instruments):
            raise ValueError("duplicate review instrument")

        evidence_by_instrument = {}
        risk_by_instrument = {}
        failures: list[ReviewFailure] = []

        for instrument in instruments:
            context = context_by_instrument.get(instrument, {})
            evidence_batch = self.evidence_engine.collect(
                instrument=instrument,
                as_of=as_of,
                context=context,
            )
            # Metadata is mutable even on frozen dataclasses. A provider may reuse it.
            evidence_by_instrument[instrument] = deepcopy(evidence_batch.evidence)
            failures.extend(
                ReviewFailure(
                    instrument=instrument,
                    stage="evidence",
                    provider=failure.provider,
                    error=failure.error,
                )
                for failure in evidence_batch.failures
            )

            risk_batch = self.risk_engine.assess(
                instrument=instrument,
                as_of=as_of,
                evidence=evidence_batch.evidence,
                context=context,
            )
            risk = risk_batch.assessment
            missing = tuple(
                f"required evidence unavailable: {failure.provider}"
                for failure in evidence_batch.failures
                if failure.required
            )
            if missing:
                risk = replace(risk, overall_score=1.0, blockers=(*risk.blockers, *missing))
            risk_by_instrument[instrument] = risk
            failures.extend(
                ReviewFailure(
                    instrument=instrument,
                    stage="risk",
                    provider=failure.provider,
                    error=failure.error,
                )
                for failure in risk_batch.failures
            )

        snapshot = self.synthesizer.synthesize(
            as_of=as_of,
            evidence_by_instrument=deepcopy(evidence_by_instrument),
            risk_by_instrument=deepcopy(risk_by_instrument),
            market_context=market_context or {},
        )
        snapshot = _checked_snapshot(snapshot, as_of, evidence_by_instrument, risk_by_instrument)
        if failures:
            notes = tuple(
                f"{failure.instrument}: {failure.stage} provider {failure.provider} failed"
                for failure in failures
            )
            snapshot = replace(snapshot, notes=(*snapshot.notes, *notes))
        if self.journal is not None:
            self.journal.append(snapshot)
        return ReviewSession(snapshot=snapshot, failures=tuple(failures))
