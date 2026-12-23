"""Run an isolated synthetic registration rehearsal, never a real forecast."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from quantos.contracts import Evidence, EvidenceDomain, RiskAssessment
from quantos.decision import RuleBasedDecisionSynthesizer
from quantos.decision.registration import ForecastDraft, ForecastJournal, ReviewReceipt
from quantos.evidence import EvidenceEngine
from quantos.learning import EvidenceLink, EvidenceRole, HypothesisSpec, KnowledgeKind
from quantos.risk import RiskEngine
from quantos.workspace import AnalystReviewEngine
from quantos.workspace.forecast import hypothesis_card, register_reviewed_forecast

AT = datetime(2020, 1, 1, tzinfo=UTC)
TEXT = "Synthetic observation only."
LINK = EvidenceLink(
    "fixture-1",
    "fixture://local/one",
    "synthetic.example",
    sha256(TEXT.encode()).hexdigest(),
    AT,
    AT,
    AT,
    KnowledgeKind.OBSERVATION,
    EvidenceRole.CONTEXT,
)


class Fixture:
    name = "fixture"

    def collect_evidence(self, **kwargs):
        if kwargs["context"].get("missing"):
            raise ValueError("missing input")
        return (
            Evidence(
                EvidenceDomain.STRATEGY,
                self.name,
                TEXT,
                AT,
                0.9,
                0.8,
                metadata={
                    "evidence_id": LINK.evidence_id,
                    "canonical_uri": LINK.source_uri,
                    "source_family": LINK.source_family,
                    "version_id": LINK.content_sha256,
                    "first_seen_at": AT.isoformat(),
                    "recorded_at": AT.isoformat(),
                },
            ),
        )

    def assess(self, **kwargs):
        return RiskAssessment(0.1, blockers=("veto",) if kwargs["context"].get("veto") else ())


def _session(**context):
    engine = AnalystReviewEngine(
        evidence_engine=EvidenceEngine((Fixture(),), required_providers=("fixture",)),
        risk_engine=RiskEngine((Fixture(),)),
        synthesizer=RuleBasedDecisionSynthesizer(),
    )
    return engine.review(
        instruments=("TEST",),
        as_of=AT,
        context_by_instrument={"TEST": context},
    )


def candidate(**context):
    return _session(**context).snapshot.candidates[0]


def draft():
    spec = HypothesisSpec(
        "demo",
        1,
        AT,
        "Synthetic change",
        "Simulated mechanism",
        ("TEST",),
        3600,
        "Fixture only",
        "No change",
        "Value does not increase",
        ("Simulated change may reverse",),
        (LINK,),
    )
    return ForecastDraft(
        "f1", spec, "Test value increases", 0.55, "data-v1", "rule-v1", "unused", "unused"
    )


def fixture_review(plan, item, at):
    return ReviewReceipt("synthetic-reviewer", at, plan.fingerprint(item), True)


def _ordered_receipts(receipts, *, through):
    """Use independent successful responses and a separately known recovery point."""
    if type(through) is not int or through < 1:
        raise ValueError("invalid recovery sequence")
    saved = {}
    for number, digest in receipts:
        if type(number) is not int or not 1 <= number <= through:
            raise ValueError("invalid receipt sequence")
        if saved.setdefault(number, digest) != digest:
            raise ValueError("conflicting receipts for one sequence")
    if len(saved) != through or len(set(saved.values())) != through:
        raise ValueError("incomplete sequence or repeated event digest")
    return tuple(saved[number] for number in range(1, through + 1))


def run():
    with TemporaryDirectory() as folder:
        path = Path(folder) / "synthetic.sqlite"
        journal = ForecastJournal.create(path)
        session = _session()
        created = datetime.now(UTC)
        plan = draft()
        plan = replace(
            plan,
            hypothesis=replace(plan.hypothesis, registered_at=created),
            register_before=created + timedelta(minutes=5),
        )
        card = hypothesis_card(session, plan)

        def simulated_decision(view):
            # Only a fixture in this temporary directory. No real approver is authenticated.
            return ReviewReceipt(
                "synthetic-reviewer", datetime.now(UTC), view["proposal_sha256"], True,
            )

        review = simulated_decision(card)
        frames = []

        def capture(action, entry=None):
            # Reopen the file for every observation. Use the data read back, not expected counts.
            rows = ForecastJournal(path).entries("demo")
            frames.append(
                {
                    "action": action,
                    "digests": [r.digest for r in rows],
                    "receipt": entry.digest if entry else None,
                    "sequence": entry.sequence if entry else None,
                }
            )

        first = register_reviewed_forecast(session, plan, review=review, journal=journal)
        capture("register", first)
        repeated = register_reviewed_forecast(
            session, plan, review=review, journal=ForecastJournal(path),
        )
        if repeated != first:
            raise RuntimeError("lost idempotency across reopen")
        capture("retry", repeated)
        changed = replace(plan, probability=0.65)
        try:
            register_reviewed_forecast(
                session, changed, review=simulated_decision(hypothesis_card(session, changed)),
                journal=journal,
            )
        except ValueError as error:
            if str(error) != "forecast identifier conflict":
                raise
            capture("conflict")
        else:
            raise RuntimeError("same identifier was overwritten")

        revised = replace(
            changed,
            forecast_id="f2",
            supersedes=first.forecast_id,
            supersedes_digest=first.digest,
            hypothesis=replace(plan.hypothesis, version=2, registered_at=datetime.now(UTC)),
        )
        renewed = simulated_decision(hypothesis_card(session, revised))
        for flag in ("missing", "veto"):
            try:
                register_reviewed_forecast(
                    _session(**{flag: True}), revised, review=renewed, journal=journal,
                )
            except ValueError as error:
                if str(error) != "blocked or mismatched candidate":
                    raise
                capture(flag)
            else:
                raise RuntimeError("blocked candidate was registered")
        second = register_reviewed_forecast(session, revised, review=renewed, journal=journal)
        capture("revision", second)
        end = journal.withdraw("f2", reviewer=renewed.reviewer, reason="synthetic withdrawal")
        capture("withdraw", end)
        rows = ForecastJournal(path).entries("demo")
        if rows != (first, second, end) or json.loads(end.payload)["original"] != second.digest:
            raise RuntimeError("history mismatch")
        backup = Path(folder) / "backup.sqlite"
        with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(backup)) as dest:
            source.backup(dest)
        # Use returned receipts, never a digest list derived from the backup itself.
        saved = [(e.sequence, e.digest) for e in (first, repeated, second, end)]
        verified = ForecastJournal(backup).verify_recovery(_ordered_receipts(saved, through=3))
        return {
            "mode": "synthetic",
            "first_review_card": card,
            "verified_backup_events": verified,
            "sqlite": sqlite3.sqlite_version,
            "frames": frames,
            "entries": [
                {
                    "id": r.forecast_id,
                    "kind": r.kind,
                    "version": r.version,
                    "sequence": r.sequence,
                    "digest": r.digest,
                    "at": r.recorded_at.isoformat(),
                    "target": r.target_end.isoformat(),
                    "payload": json.loads(r.payload),
                }
                for r in rows
            ],
        }


if __name__ == "__main__":
    print(json.dumps(run(), indent=2, allow_nan=False))
