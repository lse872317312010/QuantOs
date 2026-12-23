from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo

import pytest

from quantos.data import AnalyticalCatalog
from quantos.data import fomc as source
from quantos.data.catalog import SourceAvailabilityError
from quantos.evidence import EvidenceEngine
from quantos.evidence.fomc import FomcStatementEvidenceProvider
from quantos.learning import EvidenceRole, HypothesisSpec, KnowledgeKind

URI = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm"
BODY = b"<p>Synthetic statement.</p>\r\n<p>Fixture range: <strong>A &amp; B</strong>.</p>"
REVISION = b"<p>Synthetic correction.</p>\n<p>Fixture range: C.</p>"
PUBLISHED = datetime(2026, 10, 28, 18, tzinfo=UTC)
SEEN = datetime(2026, 11, 2, 0, tzinfo=UTC)


@pytest.fixture
def archive(tmp_path, monkeypatch):
    class Clock(datetime):
        current = SEEN + timedelta(minutes=1)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz)

    monkeypatch.setattr(source, "datetime", Clock)
    return source.FomcArchive(AnalyticalCatalog(tmp_path / "sample.duckdb")), Clock


def test_original_hash_storage_and_idempotent_retry(archive):
    repo, clock = archive
    initial = repo.record(URI, BODY, published_at=PUBLISHED, first_seen_at=SEEN)
    assert initial.version_id == sha256(BODY).hexdigest()
    assert initial.revision == 1 and initial.supersedes_version_id is None
    assert initial.recorded_at == clock.current
    reopened = source.FomcArchive(AnalyticalCatalog(repo.raw_storage_path))
    clock.current += timedelta(days=1)
    assert reopened.record(URI, BODY, published_at=PUBLISHED, first_seen_at=clock.current) == initial
    assert reopened.as_of(URI, clock.current).raw_body == BODY
    assert initial.license_uri == source.LICENSE_URI
    assert initial.attribution == source.ATTRIBUTION


def test_blank_separator_preserves_raw_bytes_and_content_paragraph_numbers(archive):
    repo, _ = archive
    body = b"<p>First.</p>\r\n<p>&nbsp;</p>\r\n<p>Second.</p>"
    version = repo.record(URI, body, published_at=PUBLISHED, first_seen_at=SEEN)
    assert version.raw_body == body
    assert version.version_id == sha256(body).hexdigest()
    assert version.paragraph(1) == "First."
    assert version.paragraph(2) == "Second."
    with pytest.raises(SourceAvailabilityError, match="paragraph 3 is missing"):
        version.paragraph(3)


@pytest.mark.parametrize("body", [b"", b"<p></p>", b"<p>&nbsp;</p>"])
def test_statement_without_content_is_rejected(archive, body):
    repo, _ = archive
    with pytest.raises(ValueError, match="complete HTML paragraphs"):
        repo.record(URI, body, published_at=PUBLISHED, first_seen_at=SEEN)


def test_late_revision_visibility_and_exact_paragraph_backlink(archive):
    repo, clock = archive
    initial = repo.record(URI, BODY, published_at=PUBLISHED, first_seen_at=SEEN)
    with pytest.raises(SourceAvailabilityError, match="no matching"):
        repo.as_of(URI, SEEN)
    provider = FomcStatementEvidenceProvider(repo, URI, 2)
    original = provider.collect_evidence(instrument="TEST", as_of=clock.current, context={})[0]
    clock.current += timedelta(days=2)
    with pytest.raises(ValueError, match="current statement version"):
        repo.record(URI, REVISION, published_at=PUBLISHED, first_seen_at=clock.current)
    correction = repo.record(
        URI, REVISION, published_at=PUBLISHED, first_seen_at=clock.current,
        supersedes_version_id=initial.version_id,
    )
    assert correction.supersedes_version_id == initial.version_id
    assert repo.as_of(URI, correction.available_at - timedelta(microseconds=1)) == initial
    assert repo.as_of(URI, correction.available_at) == correction
    assert repo.record(URI, BODY, published_at=PUBLISHED, first_seen_at=clock.current) == initial
    assert repo.as_of(URI, correction.available_at) == correction
    with pytest.raises(SourceAvailabilityError, match="no matching"):
        repo.as_of(URI, initial.available_at, version_id=correction.version_id)
    meta = original.metadata
    reopened = source.FomcArchive(AnalyticalCatalog(meta["raw_storage_path"]))
    cited = reopened.as_of(meta["canonical_uri"], clock.current, version_id=meta["version_id"])
    assert cited.paragraph(meta["paragraph_number"]) == original.summary == "Fixture range: A & B."
    assert original.available_at == initial.available_at
    assert original.directional_score == 0
    link = provider.evidence_link(clock.current, version_id=initial.version_id)
    assert link.evidence_id == meta["evidence_id"]
    assert link.kind is KnowledgeKind.OBSERVATION
    assert link.role is EvidenceRole.CONTEXT
    assert provider.evidence_link(clock.current).evidence_id != link.evidence_id


@pytest.mark.parametrize(("wall_time", "expected_hours"), [
    (datetime(2026, 11, 1, 1, 15), 1),
    (datetime(2026, 3, 8, 1, 59), 0),
])
def test_dst_fold_and_spring_gap_use_utc(archive, wall_time, expected_hours):
    repo, clock = archive
    eastern = ZoneInfo("America/New_York")
    published = wall_time.replace(tzinfo=eastern)
    seen = (
        published.replace(fold=1)
        if expected_hours
        else (wall_time + timedelta(minutes=61)).replace(tzinfo=eastern)
    )
    clock.current = seen.astimezone(UTC) + timedelta(microseconds=1)
    record = repo.record(URI, BODY, published_at=published, first_seen_at=seen)
    elapsed = timedelta(hours=1) if expected_hours else timedelta(minutes=1)
    assert record.first_seen_at - record.published_at == elapsed
    assert record.available_at == clock.current
    with pytest.raises(SourceAvailabilityError):
        repo.as_of(URI, seen)
    assert repo.as_of(URI, clock.current.astimezone(eastern)) == record


def test_future_publication_and_naive_timestamps(archive):
    repo, clock = archive
    future = clock.current + timedelta(days=1)
    with pytest.raises(ValueError, match="timezone-aware"):
        repo.record(URI, BODY, published_at=future.replace(tzinfo=None), first_seen_at=SEEN)
    with pytest.raises(ValueError, match="cannot precede"):
        repo.record(URI, BODY, published_at=future, first_seen_at=future)
    version = repo.record(URI, BODY, published_at=future, first_seen_at=SEEN)
    assert version.available_at == future
    with pytest.raises(SourceAvailabilityError):
        repo.as_of(URI, clock.current)
    with pytest.raises(ValueError, match="timezone-aware"):
        repo.as_of(URI, future.replace(tzinfo=None))
    assert repo.as_of(URI, future) == version


def test_reprint_preserves_source_family_for_evidence_count(archive):
    repo, clock = archive
    repo.record(URI, BODY, published_at=PUBLISHED, first_seen_at=SEEN)
    original = FomcStatementEvidenceProvider(repo, URI, 1).evidence_link(clock.current)
    reprint = replace(original, source_uri="https://example.org/reprint", evidence_id="reprint")
    hypothesis = HypothesisSpec(
        hypothesis_id="fixture", version=1, registered_at=clock.current,
        claim="Fixture claim", mechanism="Fixture mechanism", instruments=("TEST",),
        horizon_seconds=3600, signal_definition="Fixture signal", benchmark="Fixture baseline",
        falsification_rule="Fixture failure", counterarguments=("Fixture alternative",),
        evidence=(original, reprint),
    )
    assert hypothesis.source_family_count == 1
    with pytest.raises(ValueError, match="canonical Federal Reserve"):
        repo.record(reprint.source_uri, BODY, published_at=PUBLISHED, first_seen_at=SEEN)


def test_missing_invalid_and_corrupt_inputs_degrade_through_evidence_engine(archive):
    repo, clock = archive
    provider = FomcStatementEvidenceProvider(repo, URI, 2)
    engine = EvidenceEngine((provider,), required_providers=(provider.name,))

    def failure():
        batch = engine.collect(instrument="TEST", as_of=clock.current, context={})
        assert batch.evidence == ()
        assert len(batch.failures) == 1 and batch.failures[0].required
        return batch.failures[0].error

    assert "no matching" in failure()
    with pytest.raises(ValueError, match="unexpected tag"):
        repo.record(URI, b"<p><img src='logo'></p>", published_at=PUBLISHED, first_seen_at=SEEN)
    assert "no matching" in failure()
    repo.record(URI, b"<p>Only one.</p>", published_at=PUBLISHED, first_seen_at=SEEN)
    assert "paragraph 2 is missing" in failure()
    with repo.catalog.connection() as con:
        con.execute("UPDATE quantos_fomc_statements SET raw_body = ?", [BODY])
    assert "SHA-256 mismatch" in failure()


@pytest.mark.parametrize("offset_days", [-1, 1], ids=["premature", "delayed"])
def test_inconsistent_availability_neither_leaks_revision_nor_revives_old_text(
    archive, offset_days,
):
    repo, clock = archive
    first = repo.record(URI, BODY, published_at=PUBLISHED, first_seen_at=SEEN)
    clock.current += timedelta(days=2)
    second = repo.record(
        URI, REVISION, published_at=PUBLISHED, first_seen_at=clock.current,
        supersedes_version_id=first.version_id,
    )
    shifted = second.available_at + timedelta(days=offset_days)
    with repo.catalog.connection() as con:
        con.execute(
            "UPDATE quantos_fomc_statements SET available_at = ? WHERE revision = 2", [shifted],
        )

    # Both clocks place the revision in the future at the earlier cutoff.
    cutoff = min(shifted, second.available_at)
    assert repo.as_of(URI, cutoff - timedelta(microseconds=1)) == first
    assert repo.as_of(URI, cutoff, version_id=first.version_id) == first
    provider = FomcStatementEvidenceProvider(repo, URI, 2)
    with pytest.raises(SourceAvailabilityError, match="available_at"):
        repo.as_of(URI, cutoff)
    with pytest.raises(SourceAvailabilityError, match="available_at"):
        provider.evidence_link(cutoff, version_id=second.version_id)
    with pytest.raises(SourceAvailabilityError, match="available_at"):
        repo.record(URI, REVISION, published_at=PUBLISHED, first_seen_at=clock.current)


@pytest.mark.parametrize(("field", "bad_value"), [
    ("source_family", "independent-reprint"),
    ("license_uri", "https://example.org/not-the-licence"),
    ("attribution", "Unknown publisher"),
    ("first_seen_at", SEEN + timedelta(days=1)),
])
def test_corrupt_provenance_blocks_required_evidence_and_revision_append(
    archive, field, bad_value,
):
    repo, clock = archive
    first = repo.record(URI, BODY, published_at=PUBLISHED, first_seen_at=SEEN)
    with repo.catalog.connection() as con:
        con.execute(f"UPDATE quantos_fomc_statements SET {field} = ?", [bad_value])
    clock.current += timedelta(days=2)
    provider = FomcStatementEvidenceProvider(repo, URI, 1)
    engine = EvidenceEngine((provider,), required_providers=(provider.name,))
    batch = engine.collect(instrument="TEST", as_of=clock.current, context={})
    assert not batch.evidence
    assert len(batch.failures) == 1 and batch.failures[0].required
    with pytest.raises(SourceAvailabilityError):
        repo.record(
            URI, REVISION, published_at=PUBLISHED, first_seen_at=clock.current,
            supersedes_version_id=first.version_id,
        )
    with repo.catalog.connection() as con:
        assert con.execute("SELECT version_id FROM quantos_fomc_statements").fetchall() == [
            (first.version_id,),
        ]


@pytest.mark.parametrize("damage", [
    "UPDATE quantos_fomc_statements SET supersedes_version_id = NULL WHERE revision = 2",
    "UPDATE quantos_fomc_statements SET supersedes_version_id = version_id WHERE revision = 2",
    "DELETE FROM quantos_fomc_statements WHERE revision = 2",
    "UPDATE quantos_fomc_statements SET revision = 4 WHERE revision = 3",
    "UPDATE quantos_fomc_statements SET raw_body = 'wrong' WHERE revision = 2",
], ids=["missing-link", "self-link", "missing-parent", "gap", "damaged-parent"])
def test_broken_ancestry_blocks_evidence_retry_and_append_but_preserves_old_citation(
    archive, damage,
):
    repo, clock = archive
    first = repo.record(URI, BODY, published_at=PUBLISHED, first_seen_at=SEEN)
    clock.current += timedelta(days=1)
    second = repo.record(
        URI, REVISION, published_at=PUBLISHED, first_seen_at=clock.current,
        supersedes_version_id=first.version_id,
    )
    clock.current += timedelta(days=1)
    third = repo.record(
        URI, b"<p>Third.</p>", published_at=PUBLISHED, first_seen_at=clock.current,
        supersedes_version_id=second.version_id,
    )
    assert repo.as_of(URI, clock.current) == third
    with repo.catalog.connection() as con:
        con.execute(damage)

    assert repo.as_of(URI, second.available_at - timedelta(microseconds=1)) == first
    assert repo.as_of(URI, clock.current, version_id=first.version_id) == first
    provider = FomcStatementEvidenceProvider(repo, URI, 1)
    engine = EvidenceEngine((provider,), required_providers=(provider.name,))
    batch = engine.collect(instrument="TEST", as_of=clock.current, context={})
    assert not batch.evidence
    assert len(batch.failures) == 1 and batch.failures[0].required
    with pytest.raises(SourceAvailabilityError):
        provider.evidence_link(clock.current, version_id=third.version_id)
    for body in (third.raw_body, b"<p>Fourth.</p>"):
        with pytest.raises(SourceAvailabilityError):
            repo.record(
                URI, body, published_at=PUBLISHED, first_seen_at=clock.current,
                supersedes_version_id=third.version_id,
            )
    with repo.catalog.connection() as con:
        assert not con.execute(
            "SELECT 1 FROM quantos_fomc_statements WHERE raw_body = ?", [b"<p>Fourth.</p>"],
        ).fetchall()


def test_revision_clocks_may_tie_but_not_reverse_even_if_each_row_is_consistent(archive):
    repo, clock = archive
    first = repo.record(URI, BODY, published_at=PUBLISHED, first_seen_at=SEEN)
    second = repo.record(
        URI, REVISION, published_at=PUBLISHED, first_seen_at=SEEN,
        supersedes_version_id=first.version_id,
    )
    assert repo.as_of(URI, clock.current) == second
    with repo.catalog.connection() as con:
        con.execute(
            "UPDATE quantos_fomc_statements SET first_seen_at = ? WHERE revision = 2",
            [SEEN - timedelta(seconds=1)],
        )
    with pytest.raises(SourceAvailabilityError, match="clocks moved backwards"):
        repo.as_of(URI, clock.current)
    assert repo.record(URI, BODY, published_at=PUBLISHED, first_seen_at=SEEN) == first


def test_later_publication_cannot_hide_a_rollback_on_append(archive):
    repo, clock = archive
    first = repo.record(URI, BODY, published_at=PUBLISHED, first_seen_at=SEEN)
    release = first.recorded_at + timedelta(hours=1)
    seen = SEEN + timedelta(seconds=10)
    clock.current = first.recorded_at - timedelta(microseconds=1)
    with pytest.raises(ValueError, match="revision clocks"):
        repo.record(
            URI, REVISION, published_at=release, first_seen_at=seen,
            supersedes_version_id=first.version_id,
        )
    assert repo.as_of(URI, release) == first

    # A retry after the clock catches up may share its predecessor's write instant.
    clock.current = first.recorded_at
    second = repo.record(
        URI, REVISION, published_at=release, first_seen_at=seen,
        supersedes_version_id=first.version_id,
    )
    assert second.revision == 2 and second.recorded_at == first.recorded_at
    assert repo.as_of(URI, release - timedelta(microseconds=1)) == first
    assert repo.as_of(URI, release) == second


def test_reopened_revision_with_an_earlier_write_blocks_only_the_damaged_chain(archive):
    repo, clock = archive
    first = repo.record(URI, BODY, published_at=PUBLISHED, first_seen_at=SEEN)
    release = first.recorded_at + timedelta(hours=1)
    clock.current += timedelta(minutes=1)
    second = repo.record(
        URI, REVISION, published_at=release, first_seen_at=SEEN + timedelta(seconds=10),
        supersedes_version_id=first.version_id,
    )
    # The row itself still satisfies first_seen <= recorded <= published == available.
    with repo.catalog.connection() as con:
        con.execute(
            "UPDATE quantos_fomc_statements SET recorded_at = ? WHERE revision = 2",
            [first.recorded_at - timedelta(microseconds=1)],
        )
    reopened = source.FomcArchive(AnalyticalCatalog(repo.raw_storage_path))
    assert reopened.as_of(URI, release - timedelta(microseconds=1)) == first
    assert reopened.as_of(URI, release, version_id=first.version_id) == first
    provider = FomcStatementEvidenceProvider(reopened, URI, 1)
    engine = EvidenceEngine((provider,), required_providers=(provider.name,))
    batch = engine.collect(instrument="TEST", as_of=release, context={})
    assert not batch.evidence and len(batch.failures) == 1 and batch.failures[0].required
    with pytest.raises(SourceAvailabilityError, match="clocks moved backwards"):
        reopened.as_of(URI, release, version_id=second.version_id)
    with pytest.raises(SourceAvailabilityError, match="clocks moved backwards"):
        reopened.record(
            URI, b"<p>Third.</p>", published_at=release, first_seen_at=clock.current,
            supersedes_version_id=second.version_id,
        )
