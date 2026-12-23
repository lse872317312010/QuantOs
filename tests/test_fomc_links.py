"""Resolve saved citations through the local FOMC archive with synthetic data only."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from quantos.data import AnalyticalCatalog, fomc
from quantos.data.catalog import SourceAvailabilityError
from quantos.decision import RuleBasedDecisionSynthesizer
from quantos.decision.registration import ForecastJournal
from quantos.evidence import EvidenceEngine
from quantos.evidence import fomc as evidence
from quantos.learning import EvidenceLink, EvidenceRole, KnowledgeKind
from quantos.risk import RiskEngine
from quantos.workspace import AnalystReviewEngine

URI = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20201028a.htm"
BODY = b"<p>Example &amp; text.</p><p>&nbsp;</p><p>Example &amp; text.</p>"
AT = datetime(2020, 11, 1, 5, 15, tzinfo=UTC)
TICK = timedelta(microseconds=1)


@pytest.fixture
def sample(tmp_path, monkeypatch):
    class Clock(datetime):
        at = AT

        @classmethod
        def now(cls, tz=None):
            return cls.at.astimezone(tz)

    monkeypatch.setattr(fomc, "datetime", Clock)
    archive = fomc.FomcArchive(AnalyticalCatalog(tmp_path / "statements.duckdb"))
    archive.record(
        URI,
        BODY,
        published_at=AT - timedelta(days=3),
        first_seen_at=AT - timedelta(minutes=1),
    )
    provider = evidence.FomcStatementEvidenceProvider(archive, URI, 2)
    return archive, provider, provider.evidence_link(AT), Clock


def test_saved_link_replays_exact_paragraph_across_revisions_and_repeated_hour(sample):
    archive, provider, original, clock = sample
    before = AT.astimezone(ZoneInfo("America/New_York"))
    clock.at += timedelta(hours=1)
    after = clock.at.astimezone(before.tzinfo)
    assert before.fold == 0 and after.fold == 1
    revised = archive.record(
        URI,
        b"<p>New first.</p><p>New second.</p>",
        published_at=original.published_at,
        first_seen_at=after,
        supersedes_version_id=original.content_sha256,
    )
    correction = provider.evidence_link(after)
    reopened = fomc.FomcArchive(AnalyticalCatalog(archive.raw_storage_path))
    with pytest.raises(SourceAvailabilityError):
        evidence.resolve_fomc_link(reopened, correction, as_of=before)
    with pytest.raises(SourceAvailabilityError):
        evidence.resolve_fomc_link(reopened, correction, as_of=revised.available_at - TICK)
    with pytest.raises(ValueError, match="timezone-aware"):
        evidence.resolve_fomc_link(reopened, original, as_of=after.replace(tzinfo=None))

    original_row = evidence.resolve_fomc_link(reopened, original, as_of=after)
    assert original_row == provider.collect_evidence(instrument="TEST", as_of=before, context={})[0]
    assert original_row.summary == "Example & text."
    assert original_row.metadata["paragraph_number"] == 2
    assert evidence.resolve_fomc_link(reopened, correction, as_of=after).summary == "New second."
    with archive.catalog.connection() as con:
        con.execute("UPDATE quantos_fomc_statements SET raw_body = 'damaged' WHERE revision = 2")
    assert evidence.resolve_fomc_link(reopened, original, as_of=after) == original_row
    with pytest.raises(SourceAvailabilityError, match="SHA-256"):
        evidence.resolve_fomc_link(reopened, correction, as_of=after)


@pytest.mark.parametrize("hour", [0, 7], ids=["utc-midnight", "ny-spring-gap"])
def test_recorded_revision_stays_hidden_until_publication(sample, hour):
    archive, provider, original, clock = sample
    published = datetime(2021, 3, 14, hour, tzinfo=UTC)
    clock.at = published - TICK
    archive.record(
        URI,
        b"<p>Updated.</p><p>Held until publication.</p>",
        published_at=published,
        first_seen_at=clock.at,
        supersedes_version_id=original.content_sha256,
    )
    link = provider.evidence_link(published)
    eastern = ZoneInfo("America/New_York")
    with pytest.raises(SourceAvailabilityError):
        evidence.resolve_fomc_link(archive, link, as_of=clock.at.astimezone(eastern))
    row = evidence.resolve_fomc_link(archive, link, as_of=published.astimezone(eastern))
    assert row.summary == "Held until publication."
    assert row.available_at == published


def test_same_id_and_availability_do_not_hide_another_reception_clock(sample):
    archive, provider, saved, _ = sample
    with archive.catalog.connection() as con:
        con.execute(
            "UPDATE quantos_fomc_statements SET first_seen_at = first_seen_at + INTERVAL 1 SECOND"
        )
    current = provider.evidence_link(AT)
    assert current.evidence_id == saved.evidence_id
    assert current.available_at == saved.available_at
    assert current.first_seen_at != saved.first_seen_at
    with pytest.raises(SourceAvailabilityError, match="citation"):
        evidence.resolve_fomc_link(archive, saved, as_of=AT)


def test_invalid_link_or_damaged_source_cannot_supply_an_observation(sample):
    archive, _, saved, _ = sample
    for bad in (
        replace(saved, evidence_id="unknown"),
        replace(saved, content_sha256="0" * 64),
        replace(saved, source_family="reprint"),
        replace(saved, source_uri=URI.replace("20201028", "20201029")),
        replace(saved, published_at=saved.published_at - TICK),
        replace(saved, recorded_at=saved.recorded_at - TICK),
        replace(saved, kind=KnowledgeKind.CAUSAL_HYPOTHESIS),
    ):
        with pytest.raises(SourceAvailabilityError):
            evidence.resolve_fomc_link(archive, bad, as_of=AT)
    with archive.catalog.connection() as con:
        con.execute("UPDATE quantos_fomc_statements SET extraction_version = 'unknown'")
        with pytest.raises(SourceAvailabilityError, match="extraction"):
            evidence.resolve_fomc_link(archive, saved, as_of=AT)
        con.execute("UPDATE quantos_fomc_statements SET raw_body = 'damaged'")
    with pytest.raises(SourceAvailabilityError, match="SHA-256"):
        evidence.resolve_fomc_link(archive, saved, as_of=AT)


@pytest.fixture
def reviewed_fomc(sample, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import probe_p3_registration as demo

    archive, provider, saved, _ = sample
    engine = AnalystReviewEngine(
        evidence_engine=EvidenceEngine(
            (demo.Fixture(), provider), required_providers=(provider.name,)
        ),
        risk_engine=RiskEngine((demo.Fixture(),)),
        synthesizer=RuleBasedDecisionSynthesizer(),
    )
    session = engine.review(instruments=("TEST",), as_of=AT, context_by_instrument={})
    assert not session.failures
    (candidate,) = session.snapshot.candidates
    plan = demo.draft()
    link = replace(saved, role=EvidenceRole.CONTRADICTS)
    hypothesis = replace(plan.hypothesis, registered_at=AT, evidence=(demo.LINK, link))
    draft = replace(plan, hypothesis=hypothesis)
    journal = ForecastJournal.create(tmp_path / "rehearsal.sqlite")
    return archive, candidate, draft, journal, demo


@pytest.mark.parametrize(("kind", "strip_kind"), [
    ("INTERPRETATION", False),
    ("STATISTICAL_ASSOCIATION", False),
    ("CAUSAL_HYPOTHESIS", False),
    ("CAUSAL_HYPOTHESIS", True),
])
def test_fomc_observation_cannot_be_relabelled_at_registration(reviewed_fomc, kind, strip_kind):
    _, candidate, draft, journal, demo = reviewed_fomc
    if strip_kind:
        rows = tuple(
            replace(row, metadata={k: v for k, v in row.metadata.items() if k != "kind"})
            for row in candidate.evidence
        )
        candidate = replace(candidate, evidence=rows)
    review = demo.fixture_review(draft, candidate, AT)
    original, citation = draft.hypothesis.evidence
    changed = replace(citation, kind=KnowledgeKind(kind))
    relabelled = replace(draft, hypothesis=replace(draft.hypothesis, evidence=(original, changed)))
    with pytest.raises(ValueError, match="citation provenance"):
        relabelled.fingerprint(candidate)
    with pytest.raises(ValueError, match="citation provenance"):
        journal.register(relabelled, candidate, review)
    assert journal.entries(draft.hypothesis.hypothesis_id) == ()


def test_reopen_hypothesis_link_without_the_candidate_or_paragraph_number(reviewed_fomc):
    archive, candidate, draft, journal, demo = reviewed_fomc
    hypothesis = draft.hypothesis
    receipt = journal.register(draft, candidate, demo.fixture_review(draft, candidate, AT))

    (recovered,) = ForecastJournal(journal.path).entries(hypothesis.hypothesis_id)
    assert recovered.digest == receipt.digest
    proposal = json.loads(recovered.payload)["proposal"]
    raw = proposal["hypothesis"]["evidence"][1]
    for field in ("published_at", "first_seen_at", "recorded_at"):
        raw[field] = datetime.fromisoformat(raw[field])
    raw["kind"], raw["role"] = KnowledgeKind(raw["kind"]), EvidenceRole(raw["role"])
    citation = EvidenceLink(**raw)
    row = evidence.resolve_fomc_link(
        fomc.FomcArchive(AnalyticalCatalog(archive.raw_storage_path)),
        citation,
        as_of=datetime.fromisoformat(proposal["as_of"]),
    )
    assert citation.role is EvidenceRole.CONTRADICTS
    assert row.metadata["role"] == EvidenceRole.CONTEXT.value
    assert row.metadata["paragraph_number"] == 2
    assert row in candidate.evidence
