"""Exercise the analyst handoff with synthetic archives, quotes and simulated decisions."""

import json
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from test_p1_review import BASIS, INSTRUMENT, REVIEW, TICK, URI, archive, market, review_engine  # noqa: F401 - P1 synthetic fixtures

from quantos.contracts import DecisionSnapshot
from quantos.decision import registration as reg
from quantos.evidence.fomc import FomcStatementEvidenceProvider, resolve_fomc_link
from quantos.learning import EvidenceRole
from quantos.workspace import ReviewFailure, ReviewSession
from quantos.workspace.forecast import hypothesis_card, register_reviewed_forecast


@pytest.fixture
def flow(request, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import probe_p3_registration as demo

    source_archive = request.getfixturevalue("archive")
    build, paths = request.getfixturevalue("market")
    engine = request.getfixturevalue("review_engine")
    source = FomcStatementEvidenceProvider(source_archive, URI, 1)
    link = replace(source.evidence_link(REVIEW), role=EvidenceRole.CONTRADICTS)
    spec = replace(
        demo.draft().hypothesis, registered_at=REVIEW, claim="演练中的判断",
        instruments=(INSTRUMENT,), evidence=(link,),
    )
    plan = replace(demo.draft(), hypothesis=spec, register_before=REVIEW + timedelta(seconds=3))
    journal = reg.ForecastJournal.create(tmp_path / "sample.sqlite")
    monkeypatch.setattr(reg, "_now", lambda: REVIEW + TICK)

    def session(at=REVIEW):
        return engine.review(
            instruments=(INSTRUMENT,), as_of=at,
            context_by_instrument={INSTRUMENT: {"snapshot": build(at)}},
        )

    return session, plan, journal, paths


def _digest(value):
    text = json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))
    return sha256(text.encode("utf-8")).hexdigest()


def test_review_matches_the_saved_candidate_and_registration(
    flow, request, monkeypatch,
):
    source_archive = request.getfixturevalue("archive")
    engine = request.getfixturevalue("review_engine")
    build, plan, journal, _ = flow
    session = build()
    card = hypothesis_card(session, plan)
    assert card["state"] == "CANDIDATE" and not card["failures"]
    assert card["forecast"]["probability"] == plan.probability != card["heuristics"]["confidence"]
    assert card["heuristics"]["purpose"] == "review_ranking_only"
    assert card["as_of"] == card["draft_at"] == REVIEW.isoformat()
    assert card["as_of_local"] == REVIEW.astimezone(ZoneInfo("Asia/Shanghai")).isoformat()
    assert "registered_at" not in card["hypothesis"]
    assert source_archive.raw_storage_path not in json.dumps(card)
    cited, = (row for row in card["evidence"] if row["citation_id"])
    link, = plan.hypothesis.evidence
    assert cited["citation_id"] == link.evidence_id
    assert cited["summary"] == resolve_fomc_link(source_archive, link, as_of=REVIEW).summary
    assert card["hypothesis"]["evidence"][0]["role"] == "CONTRADICTS"
    assert any(s["source"] == BASIS for s in card["evidence"])
    assert len(card["evidence"]) == len(session.snapshot.candidates[0].evidence)
    assert journal.entries(plan.hypothesis.hypothesis_id) == ()

    # Independent projection from what the reviewer sees and the saved decision.
    saved, = engine.journal.entries()[0]["candidates"]
    combined = card["forecast"] | {k: card[k] for k in ("hypothesis", "draft_at", "as_of")}
    assert combined["candidate_sha256"] == _digest(saved)
    assert card["proposal_sha256"] == _digest(combined)
    review = reg.ReviewReceipt("simulated", REVIEW, card["proposal_sha256"], True)
    first = register_reviewed_forecast(session, plan, review=review, journal=journal)
    assert json.loads(first.payload)["proposal"] == combined
    assert first.recorded_at == REVIEW + TICK
    assert first.target_end == first.recorded_at + timedelta(seconds=plan.hypothesis.horizon_seconds)
    end = journal.withdraw(plan.forecast_id, reviewer="simulated", reason="exercise")
    monkeypatch.setattr(reg, "_now", lambda: REVIEW + timedelta(days=2))
    reopened = reg.ForecastJournal(journal.path)
    assert reopened.verify_recovery((first.digest, end.digest)) == 2
    assert register_reviewed_forecast(session, plan, review=review, journal=reopened) == first
    assert reopened.entries(plan.hypothesis.hypothesis_id) == (first, end)


@pytest.mark.parametrize("side", [0, 1])
def test_missing_market_data_preserves_source_but_prevents_registration(flow, side):
    build, plan, journal, paths = flow
    before = hypothesis_card(build(), plan)
    review = reg.ReviewReceipt("simulated", REVIEW, before["proposal_sha256"], True)
    paths[side].unlink()
    failed = build()
    card = hypothesis_card(failed, plan.hypothesis)
    assert card["state"] == "BLOCKED" and card["risk"]["blockers"]
    assert card["forecast"] is card["proposal_sha256"] is None
    assert any(row["citation_id"] for row in card["evidence"])
    assert any(f["provider"] == BASIS for f in card["failures"])
    with pytest.raises(ValueError, match="blocked"):
        register_reviewed_forecast(failed, plan, review=review, journal=journal)
    assert not journal.entries(plan.hypothesis.hypothesis_id)


def test_stale_pair_can_be_inspected_without_a_probability(flow):
    build, plan, journal, _ = flow
    late = REVIEW + timedelta(seconds=30)
    degraded = build(late)
    spec = replace(plan.hypothesis, registered_at=late)
    card = hypothesis_card(degraded, spec, timezone="America/New_York")
    assert card["state"] == "INVESTIGATE" and card["risk"]["warnings"]
    assert card["as_of_local"] == late.astimezone(ZoneInfo("America/New_York")).isoformat()
    assert card["forecast"] is card["proposal_sha256"] is None
    with pytest.raises(ValueError, match="blocked"):
        hypothesis_card(degraded, replace(plan, hypothesis=spec, register_before=late + TICK))
    assert not journal.entries(spec.hypothesis_id)


@pytest.fixture
def example(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import probe_p3_registration as demo

    item = demo.candidate()
    plan = replace(demo.draft(), register_before=REVIEW + TICK)
    session = ReviewSession(DecisionSnapshot(item.as_of, {}, (item,)))
    journal = reg.ForecastJournal.create(tmp_path / "forecast.sqlite")
    monkeypatch.setattr(reg, "_now", lambda: REVIEW)
    return session, item, plan, journal


def test_selects_by_instrument_and_rejects_mismatched_snapshots(example):
    session, item, plan, journal = example
    other = replace(item, instrument="OTHER")
    expected = hypothesis_card(session, plan)
    review = reg.ReviewReceipt("simulated", REVIEW, expected["proposal_sha256"], True)
    both = replace(session, snapshot=replace(session.snapshot, candidates=(other, item)))
    assert hypothesis_card(both, plan) == expected
    for snap in (
        replace(session.snapshot, candidates=(other,)),
        replace(session.snapshot, candidates=(item, item)),
        replace(session.snapshot, as_of=item.as_of + TICK),
    ):
        wrong = replace(session, snapshot=snap)
        with pytest.raises(ValueError, match="one matching candidate"):
            hypothesis_card(wrong, plan.hypothesis)
        with pytest.raises(ValueError, match="one matching candidate"):
            register_reviewed_forecast(wrong, plan, review=review, journal=journal)
    assert journal.entries("demo") == ()


def test_changed_market_input_with_same_score_cannot_reuse_review(example):
    session, item, plan, journal = example
    original, = item.evidence

    def market_session(text):
        quote = replace(original, source="market", summary=text, metadata={})
        candidate = replace(item, evidence=(original, quote))
        return replace(session, snapshot=replace(session.snapshot, candidates=(candidate,)))

    before, after = market_session("111 bps"), market_session("222 bps")
    card, changed = hypothesis_card(before, plan), hypothesis_card(after, plan)
    assert card["heuristics"] == changed["heuristics"]
    assert card["evidence"][1]["summary"] == "111 bps"
    assert changed["evidence"][1]["summary"] == "222 bps"
    assert changed["proposal_sha256"] != card["proposal_sha256"]
    review = reg.ReviewReceipt("simulated", REVIEW, card["proposal_sha256"], True)
    with pytest.raises(ValueError, match="approved review"):
        register_reviewed_forecast(after, plan, review=review, journal=journal)
    assert not journal.entries("demo")


def test_no_implicit_approval_or_overriding_risk(example):
    session, item, plan, journal = example
    card = hypothesis_card(session, plan)
    review = reg.ReviewReceipt("simulated", REVIEW, card["proposal_sha256"], True)
    failed = ReviewFailure(item.instrument, "risk", "check", "private diagnostics")
    wrong = replace(session, failures=(failed,))
    with pytest.raises(ValueError, match="failed risk"):
        register_reviewed_forecast(wrong, plan, review=review, journal=journal)
    optional = replace(session, failures=(replace(failed, stage="evidence"),))
    assert "private diagnostics" not in json.dumps(hypothesis_card(optional, plan))
    for draft, decision in (
        (plan, None), (plan, replace(review, approved=False)),
        (replace(plan, register_before=None), review),
        (replace(plan, probability=1), review),
        (replace(plan, prompt_version="changed"), review),
    ):
        with pytest.raises(ValueError):
            register_reviewed_forecast(session, draft, review=decision, journal=journal)
    item.evidence[0].metadata["source_family"] = "changed"
    with pytest.raises(ValueError, match="citation provenance"):
        hypothesis_card(session, plan.hypothesis)
    with pytest.raises(ValueError, match="citation provenance"):
        register_reviewed_forecast(session, plan, review=review, journal=journal)
    assert not journal.entries("demo")
