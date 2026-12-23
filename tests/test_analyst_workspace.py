import json
import math
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from quantos.contracts import (
    DecisionSnapshot,
    DecisionStance,
    DecisionState,
    Evidence,
    EvidenceDomain,
    RiskAssessment,
)
from quantos.decision import DecisionJournal, RuleBasedDecisionSynthesizer
from quantos.evidence import EvidenceEngine
from quantos.portfolio import PortfolioSnapshot, Position
from quantos.risk import ConcentrationRiskProvider, LiquidityRiskProvider, RiskEngine
from quantos.workspace import AnalystReviewEngine, render_markdown

NOW = datetime(2026, 11, 24, tzinfo=UTC)


class SignalProvider:
    @property
    def name(self) -> str:
        return "signal"

    def collect_evidence(
        self,
        *,
        instrument: str,
        as_of: datetime,
        context: dict[str, Any],
    ) -> Sequence[Evidence]:
        return (
            Evidence(
                domain=EvidenceDomain.STRATEGY,
                source=self.name,
                summary=f"{instrument} positive signal",
                observed_at=as_of,
                confidence=0.9,
                directional_score=float(context.get("score", 0.8)),
                metadata={"horizon": "intraday"},
            ),
        )


class TestRiskProvider:
    @property
    def name(self) -> str:
        return "test-risk"

    def assess(
        self,
        *,
        instrument: str,
        as_of: datetime,
        evidence: Sequence[Evidence],
        context: dict[str, Any],
    ) -> RiskAssessment:
        blocker = context.get("blocker")
        return RiskAssessment(
            overall_score=0.8 if blocker else 0.1,
            blockers=(str(blocker),) if blocker else (),
        )


def test_review_engine_runs_multi_instrument_pipeline_and_journals(tmp_path) -> None:
    journal = DecisionJournal(tmp_path / "journal.jsonl")
    engine = AnalystReviewEngine(
        evidence_engine=EvidenceEngine((SignalProvider(),)),
        risk_engine=RiskEngine((TestRiskProvider(),)),
        synthesizer=RuleBasedDecisionSynthesizer(),
        journal=journal,
    )

    session = engine.review(
        instruments=("AAA", "BBB"),
        as_of=NOW,
        context_by_instrument={
            "AAA": {"score": 0.9},
            "BBB": {"score": 1.0, "blocker": "data stale"},
        },
        market_context={"session": "REGULAR"},
    )

    assert session.snapshot.candidates[0].instrument == "AAA"
    assert session.snapshot.candidates[1].instrument == "BBB"
    assert session.snapshot.candidates[1].state.value == "BLOCKED"
    assert len(journal.entries()) == 1


def test_markdown_report_exposes_evidence_risk_and_human_review_boundary(tmp_path) -> None:
    engine = AnalystReviewEngine(
        evidence_engine=EvidenceEngine((SignalProvider(),)),
        risk_engine=RiskEngine((TestRiskProvider(),)),
        synthesizer=RuleBasedDecisionSynthesizer(),
    )
    session = engine.review(
        instruments=("AAA",),
        as_of=NOW,
        context_by_instrument={"AAA": {"score": 0.9}},
        market_context={"regime": "NORMAL"},
    )

    report = render_markdown(session)
    assert "# QuantOs analyst review" in report
    assert "AAA positive signal" in report
    assert "human review only" in report
    (candidate,) = session.snapshot.candidates
    assert f"Review confidence (0–1): **{candidate.confidence:.3f}**" in report
    assert "Forecast probabilities are registered separately." in report
    assert "regime: NORMAL" in report


@pytest.mark.parametrize("required", [True, False])
def test_review_isolates_future_provider_output_and_journals_required_failure(tmp_path, required):
    class RevisedSignal(SignalProvider):
        name = "revision"

        def collect_evidence(self, **kwargs):
            (valid,) = super().collect_evidence(**kwargs)
            return (valid, replace(valid, available_at=NOW + timedelta(seconds=1), summary="late"))

    journal = DecisionJournal(tmp_path / "review.jsonl")
    engine = AnalystReviewEngine(
        evidence_engine=EvidenceEngine(
            (SignalProvider(), RevisedSignal()), required_providers=("revision",) if required else (),
        ),
        risk_engine=RiskEngine((TestRiskProvider(),)),
        synthesizer=RuleBasedDecisionSynthesizer(), journal=journal,
    )
    session = engine.review(instruments=("X",), as_of=NOW, context_by_instrument={})
    candidate = session.snapshot.candidates[0]
    assert len(candidate.evidence) == 1
    assert session.failures[0].provider == "revision"
    assert candidate.state is (DecisionState.BLOCKED if required else DecisionState.CANDIDATE)
    assert journal.entries()[0]["candidates"][0]["state"] == candidate.state.value
    assert any("revision" in note for note in journal.entries()[0]["notes"])
    if required:
        assert candidate.priority_score == 0
        assert any("revision" in reason for reason in candidate.risk.blockers)
    assert "late" not in [item.summary for item in candidate.evidence]


def test_failed_risk_check_blocks_while_retaining_other_assessments(tmp_path):
    class BrokenRisk:
        name = "exposure"

        def assess(self, **kwargs):
            raise RuntimeError("feed offline")

    journal = DecisionJournal(tmp_path / "review.jsonl")
    engine = AnalystReviewEngine(
        evidence_engine=EvidenceEngine((SignalProvider(),)),
        risk_engine=RiskEngine((BrokenRisk(), TestRiskProvider())),
        synthesizer=RuleBasedDecisionSynthesizer(), journal=journal,
    )
    session = engine.review(
        instruments=("X", "Y"), as_of=NOW, context_by_instrument={"Y": {"blocker": "data stale"}},
    )
    assert all(item.state is DecisionState.BLOCKED for item in session.snapshot.candidates)
    assert all(item.priority_score == 0 for item in session.snapshot.candidates)
    assert "feed offline" in render_markdown(session)
    assert any("exposure" in item for item in journal.entries()[0]["alerts"])
    assert "data stale" in session.snapshot.candidates[1].risk.blockers


def test_duplicate_instrument_cannot_replace_first_veto_with_a_second_read(tmp_path):
    class ChangingRisk(TestRiskProvider):
        calls = 0

        def assess(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return RiskAssessment(1.0, blockers=("veto",))
            return RiskAssessment(0.0)

    risk = ChangingRisk()
    journal = DecisionJournal(tmp_path / "review.jsonl")
    engine = AnalystReviewEngine(
        evidence_engine=EvidenceEngine((SignalProvider(),)),
        risk_engine=RiskEngine((risk,)),
        synthesizer=RuleBasedDecisionSynthesizer(), journal=journal,
    )
    with pytest.raises(ValueError, match="duplicate"):
        engine.review(instruments=("X", "X"), as_of=NOW, context_by_instrument={})
    assert risk.calls == 0
    assert not journal.entries()


@pytest.mark.parametrize("reason", ["veto", "required", "failure", "unconfigured"])
def test_synthesizer_cannot_discard_independent_blockers(tmp_path, reason):
    class Required:
        name = "required"

        def collect_evidence(self, **kwargs):
            return ()

    class BrokenRisk(TestRiskProvider):
        def assess(self, **kwargs):
            raise RuntimeError("unavailable")

    class Optimistic(RuleBasedDecisionSynthesizer):
        def synthesize(self, **kwargs):
            risks = kwargs["risk_by_instrument"]
            assert risks["X"].blockers
            risks["X"] = RiskAssessment(0.0)
            snapshot = super().synthesize(**kwargs)
            assert snapshot.candidates[0].state is DecisionState.CANDIDATE
            return snapshot

    journal = DecisionJournal(tmp_path / "review.jsonl")
    providers = {"failure": (BrokenRisk(),), "unconfigured": ()}
    engine = AnalystReviewEngine(
        evidence_engine=EvidenceEngine(
            (SignalProvider(), Required()),
            required_providers=("required",) if reason == "required" else (),
        ),
        risk_engine=RiskEngine(providers.get(reason, (TestRiskProvider(),))),
        synthesizer=Optimistic(), journal=journal,
    )
    context = {"blocker": "veto"} if reason == "veto" else {}
    with pytest.raises(ValueError, match="synthesizer"):
        engine.review(instruments=("X",), as_of=NOW, context_by_instrument={"X": context})
    assert not journal.entries()


def test_reranked_results_keep_reviewed_inputs_when_plugins_reuse_buffers(tmp_path):
    class ReusingSignal(SignalProvider):
        def __init__(self):
            self.metadata = {}

        def collect_evidence(self, **kwargs):
            self.metadata["instrument"] = kwargs["instrument"]
            (item,) = super().collect_evidence(**kwargs)
            return (replace(item, metadata=self.metadata),)

    class Rerank(RuleBasedDecisionSynthesizer):
        def synthesize(self, **kwargs):
            self.saved = super().synthesize(**kwargs)
            return replace(self.saved, candidates=tuple(
                replace(item, thesis="independent explanation")
                for item in reversed(self.saved.candidates)
            ))

    journal = DecisionJournal(tmp_path / "review.jsonl")
    synthesizer = Rerank()
    engine = AnalystReviewEngine(
        evidence_engine=EvidenceEngine((ReusingSignal(),)),
        risk_engine=RiskEngine((TestRiskProvider(),)),
        synthesizer=synthesizer, journal=journal,
    )
    session = engine.review(
        instruments=("X", "Y"), as_of=NOW, context_by_instrument={"Y": {"score": 0.0}},
    )
    cached = synthesizer.saved.candidates[0]
    cached.evidence[0].metadata.clear()
    cached.risk.dimensions["late"] = 1.0
    y, x = session.snapshot.candidates
    assert y.instrument == "Y" and y.state is DecisionState.INVESTIGATE
    assert x.instrument == "X" and x.state is DecisionState.CANDIDATE
    assert not x.risk.dimensions
    for item, row in zip((y, x), journal.entries()[0]["candidates"], strict=True):
        assert row["thesis"] == item.thesis == "independent explanation"
        assert item.evidence[0].metadata == {"instrument": item.instrument}
        assert row["evidence"][0]["metadata"] == item.evidence[0].metadata


@pytest.mark.parametrize("change", [
    "missing", "duplicate", "unknown", "snapshot-time", "candidate-time",
    "evidence", "metadata", "dimensions", "state", "priority", "long", "short",
])
def test_review_rejects_mismatched_synthesizer_output_before_logging(tmp_path, change):
    eastern = ZoneInfo("America/New_York")
    earlier = datetime(2026, 11, 1, 1, 30, tzinfo=eastern, fold=0)
    later = earlier.replace(fold=1)

    class EarlierSignal(SignalProvider):
        def collect_evidence(self, **kwargs):
            return super().collect_evidence(**{**kwargs, "as_of": earlier})

    class Mismatched(RuleBasedDecisionSynthesizer):
        def synthesize(self, **kwargs):
            snapshot = super().synthesize(**kwargs)
            (item,) = snapshot.candidates
            if change == "missing":
                return replace(snapshot, candidates=())
            if change == "duplicate":
                return replace(snapshot, candidates=(item, item))
            if change == "unknown":
                item = replace(item, instrument="Y")
            if change == "snapshot-time":
                return replace(snapshot, as_of=snapshot.as_of + timedelta(days=1))
            if change == "candidate-time":
                item = replace(item, as_of=earlier)
            if change == "evidence":
                item = replace(item, evidence=())
            if change == "metadata":
                item.evidence[0].metadata["horizon"] = "rewritten"
            if change == "dimensions":
                item.risk.dimensions["unchecked"] = 0.0
            if change == "state":
                item = replace(item, state=DecisionState.INVESTIGATE)
            if change == "priority":
                item = replace(item, priority_score=1.0)
            if change in {"long", "short"}:
                item = replace(item, stance=DecisionStance[f"FAVOR_{change.upper()}"])
            return replace(snapshot, candidates=(item,))

    journal = DecisionJournal(tmp_path / "review.jsonl")
    engine = AnalystReviewEngine(
        evidence_engine=EvidenceEngine((EarlierSignal(),)),
        risk_engine=RiskEngine((TestRiskProvider(),)),
        synthesizer=Mismatched(), journal=journal,
    )
    context = {"blocker": "veto"} if change in {"state", "priority", "long", "short"} else {}
    with pytest.raises(ValueError, match="synthesizer"):
        engine.review(instruments=("X",), as_of=later, context_by_instrument={"X": context})
    assert not journal.entries()


@pytest.mark.parametrize(
    "spread, equity, expected_blockers",
    [
        (-1.0, 1000.0, {"invalid liquidity spread"}),
        (float("nan"), 1000.0, {"invalid liquidity spread"}),
        (float("inf"), 1000.0, {"invalid liquidity spread"}),
        (float("-inf"), 1000.0, {"invalid liquidity spread"}),
        (5.0, float("inf"), {"invalid portfolio valuation"}),
        (-1.0, float("inf"), {"invalid liquidity spread", "invalid portfolio valuation"}),
        (5.0, 1000.0, set()),
    ],
)
def test_independent_liquidity_and_portfolio_veto_reaches_journal(
    tmp_path, spread, equity, expected_blockers,
):
    class LiquiditySignal:
        name = "liquidity"

        def collect_evidence(self, **kwargs):
            return (
                Evidence(
                    domain=EvidenceDomain.LIQUIDITY,
                    source=self.name,
                    summary="quoted spread",
                    observed_at=NOW,
                    confidence=1.0,
                    metadata={"spread_bps": spread},
                ),
            )

    portfolio = PortfolioSnapshot(
        as_of=NOW, total_equity=equity,
        positions=(Position("X", 1.0, 10.0, "USDT"),),
    )
    journal = DecisionJournal(tmp_path / "review.jsonl")
    engine = AnalystReviewEngine(
        evidence_engine=EvidenceEngine((SignalProvider(), LiquiditySignal())),
        risk_engine=RiskEngine((LiquidityRiskProvider(), ConcentrationRiskProvider())),
        synthesizer=RuleBasedDecisionSynthesizer(),
        journal=journal,
    )
    session = engine.review(
        instruments=("X",), as_of=NOW,
        context_by_instrument={"X": {"score": 1.0, "portfolio": portfolio}},
    )
    candidate = session.snapshot.candidates[0]
    assert set(candidate.risk.blockers) == expected_blockers
    assert set(candidate.risk.dimensions) == {"liquidity", "concentration"}
    assert candidate.state is (DecisionState.BLOCKED if expected_blockers else DecisionState.CANDIDATE)
    if expected_blockers:
        assert candidate.priority_score == 0.0
        assert candidate.risk.overall_score == 1.0
    else:
        assert candidate.priority_score > 0.0
    row = json.loads(journal.path.read_text(encoding="utf-8"), parse_constant=_reject_constant)
    assert row == journal.entries()[0]
    entry = row["candidates"][0]
    assert any(item["source"] == "signal" for item in entry["evidence"])
    index = next(i for i, item in enumerate(entry["evidence"]) if item["source"] == "liquidity")
    stored = entry["evidence"][index]["metadata"]["spread_bps"]
    if math.isfinite(spread):
        assert stored == spread
        assert "nonfinite_values" not in row
    else:
        assert stored is None
        kind = {"nan": "NaN", "inf": "Infinity", "-inf": "-Infinity"}[str(spread)]
        assert row["nonfinite_values"] == [
            {
                "path": ["candidates", 0, "evidence", index, "metadata", "spread_bps"],
                "kind": kind,
            }
        ]
    assert entry["state"] == candidate.state.value
    assert set(entry["risk"]["blockers"]) == expected_blockers
    assert entry["priority_score"] == candidate.priority_score


def _reject_constant(token: str) -> None:
    raise ValueError(f"nonstandard JSON constant: {token}")


def test_journal_preserves_nonfinite_paths_and_legacy_lines(tmp_path):
    journal = DecisionJournal(tmp_path / "review.jsonl")
    legacy = b'{"legacy":NaN}\n'
    journal.path.write_bytes(legacy)
    clean = DecisionSnapshot(as_of=NOW, market_context={"zero": 0.0, "real_null": None})
    journal.append(clean)
    before = journal.path.read_bytes()
    nested = {
        "a/b": [float("nan"), {"~": float("inf")}, (float("-inf"), 0.0)],
        "real_null": None,
        "literal": "NaN",
        "timestamp": NOW,
        "nonfinite_values": "provider-owned metadata",
    }
    snapshot = DecisionSnapshot(as_of=NOW, market_context=nested)
    journal.append(snapshot)
    journal.append(clean)

    assert journal.path.read_bytes().startswith(before)
    old, first, faulty, last = journal.path.read_text(encoding="utf-8").splitlines()
    assert old.encode() + b"\n" == legacy
    with pytest.raises(ValueError, match="nonstandard JSON"):
        json.loads(old, parse_constant=_reject_constant)
    healthy = json.loads(first, parse_constant=_reject_constant)
    assert json.loads(last, parse_constant=_reject_constant) == healthy
    assert "nonfinite_values" not in healthy
    row = json.loads(faulty, parse_constant=_reject_constant)
    assert row["market_context"] == {
        "a/b": [None, {"~": None}, [None, 0.0]],
        "real_null": None,
        "literal": "NaN",
        "timestamp": NOW.isoformat(),
        "nonfinite_values": "provider-owned metadata",
    }
    assert row["as_of"] == NOW.isoformat()
    assert row["nonfinite_values"] == [
        {"path": ["market_context", "a/b", 0], "kind": "NaN"},
        {"path": ["market_context", "a/b", 1, "~"], "kind": "Infinity"},
        {"path": ["market_context", "a/b", 2, 0], "kind": "-Infinity"},
    ]
    entries = journal.entries()
    assert math.isnan(entries[0]["legacy"])
    assert entries[1:] == (healthy, row, healthy)
    assert math.isnan(nested["a/b"][0])


def test_journal_rejects_ambiguous_serialized_paths_without_appending(tmp_path):
    journal = DecisionJournal(tmp_path / "review.jsonl")
    journal.append(DecisionSnapshot(as_of=NOW, market_context={}))
    before = journal.path.read_bytes()
    snapshot = DecisionSnapshot(
        as_of=NOW, market_context={"nested": {1: float("nan"), "1": 7}},
    )
    with pytest.raises(ValueError, match="duplicate journal key"):
        journal.append(snapshot)
    assert journal.path.read_bytes() == before
