"""Inspect one hypothesis and submit an independently reviewed, time-limited draft."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import asdict
from datetime import date, datetime
from zoneinfo import ZoneInfo

from quantos.contracts import DecisionCandidate, DecisionState
from quantos.decision.registration import (
    ForecastDraft,
    ForecastJournal,
    JournalEntry,
    ReviewReceipt,
    cited_evidence,
)
from quantos.learning import HypothesisSpec
from quantos.workspace.engine import ReviewSession


def _select(session: ReviewSession, spec: HypothesisSpec) -> DecisionCandidate:
    """Select by instrument, never by position or priority."""
    snapshot = session.snapshot
    matches = [c for c in snapshot.candidates if (c.instrument,) == spec.instruments]
    if len(matches) != 1 or matches[0].as_of != snapshot.as_of:
        raise ValueError("expected one matching candidate at the review cutoff")
    selected = matches[0]
    if selected.state is not DecisionState.BLOCKED and any(
        f.instrument == selected.instrument and f.stage == "risk" for f in session.failures
    ):
        raise ValueError("inconsistent review after a failed risk check")
    # Keep the rendered fields and fingerprint on the same metadata snapshot.
    return deepcopy(selected)


def _deadline(draft: ForecastDraft) -> datetime:
    if draft.register_before is None:
        raise ValueError("workspace forecasts require a reviewed registration deadline")
    return draft.register_before


def _iso(value: date) -> str:
    if not isinstance(value, date):
        raise TypeError("unexpected card field")
    return value.isoformat()


def hypothesis_card(
    session: ReviewSession,
    plan: HypothesisSpec | ForecastDraft,
    *,
    timezone: str = "Asia/Shanghai",
) -> dict:
    """Produce local review data without approving a draft or opening a journal.

    Use a hypothesis alone to inspect a non-candidate without inventing a probability.
    Only a forecast has a review fingerprint. It covers the draft and this candidate,
    excluding session notes, other instruments and provider diagnostics.
    """
    spec = plan.hypothesis if isinstance(plan, ForecastDraft) else plan
    item = _select(session, spec)
    zone = ZoneInfo(timezone)
    forecast = fingerprint = limit = None
    if isinstance(plan, ForecastDraft):
        limit = _deadline(plan).astimezone(zone)
        forecast, fingerprint = plan.proposal_for_review(item)
        hypothesis = forecast.pop("hypothesis")
        draft_at = forecast.pop("draft_at")
        forecast.pop("as_of")
    else:
        hypothesis = asdict(spec)
        draft_at = hypothesis.pop("registered_at")
    citations = cited_evidence(spec, item)
    card = {
        "draft_at": draft_at,
        "as_of": item.as_of,
        "as_of_local": item.as_of.astimezone(zone),
        "register_before_local": limit,
        "state": item.state.value,
        "stance": item.stance.value,
        "thesis": item.thesis,
        "hypothesis": hypothesis,
        "source_families": spec.source_family_count,
        "evidence": [
            {
                "citation_id": row.metadata["evidence_id"]
                if any(row is source for source in citations) else None,
                "domain": row.domain.value,
                "source": row.source,
                "summary": row.summary,
                "observed_at": row.observed_at,
                "available_at": row.available_at,
                "directional_score": row.directional_score,
                "confidence": row.confidence,
            }
            for row in item.evidence
        ],
        "alternatives": item.alternatives,
        "invalidation_conditions": item.invalidation_conditions,
        "risk": asdict(item.risk),
        "heuristics": {
            "purpose": "review_ranking_only",
            "decision_score": item.decision_score,
            "priority_score": item.priority_score,
            "confidence": item.confidence,
        },
        "failures": [
            {"stage": f.stage, "provider": f.provider}
            for f in session.failures if f.instrument == item.instrument
        ],
        "forecast": forecast,
        "proposal_sha256": fingerprint,
    }
    # Plain JSON data for a trusted local reviewer. Source text is never a command.
    return json.loads(json.dumps(card, allow_nan=False, default=_iso))


def register_reviewed_forecast(
    session: ReviewSession,
    draft: ForecastDraft,
    *,
    review: ReviewReceipt,
    journal: ForecastJournal,
) -> JournalEntry:
    """Use an external decision on the exact candidate and the sole forecast journal.

    The caller authenticates the reviewer and retains the original inputs. The
    journal verifies the receipt, deadline and lineage under its existing rules.
    """
    _deadline(draft)
    return journal.register(draft, _select(session, draft.hypothesis), review)
