from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from quantos.data import AnalyticalCatalog
from quantos.data.catalog import SourceAvailabilityError
from quantos.data.fomc import FomcArchive
from quantos.evidence.fomc import FomcStatementEvidenceProvider, resolve_fomc_link

URI = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20200101a.htm"
BODY = b"<p>Original.</p>"
REVISION = b"<p>Correction.</p>"
SEEN = datetime(2020, 11, 1, 1, 15, tzinfo=ZoneInfo("America/New_York"))
RELEASE = datetime(2090, 1, 1, 9, 14, tzinfo=UTC)
NS = pd.Timedelta(nanoseconds=1)


@pytest.fixture
def archive(tmp_path):
    return FomcArchive(AnalyticalCatalog(tmp_path / "fixture.duckdb"))


@pytest.mark.parametrize("published", [pd.Timestamp(RELEASE) + 100 * NS, pd.NaT])
def test_unrepresentable_publication_cannot_make_statement_visible_early(archive, published):
    with pytest.raises(ValueError):
        archive.record(URI, BODY, published_at=published, first_seen_at=SEEN)
    with pytest.raises(SourceAvailabilityError, match="no matching"):
        archive.as_of(URI, RELEASE)
    assert archive.record(URI, BODY, published_at=RELEASE, first_seen_at=SEEN).revision == 1


@pytest.mark.parametrize(("published", "seen"), [
    (pd.Timestamp(RELEASE) + 999 * NS, SEEN),
    (RELEASE, pd.Timestamp(SEEN) + 123 * NS),
    (RELEASE, pd.NaT),
])
def test_rejected_revision_leaves_original_citation_and_head_intact(archive, published, seen):
    original = archive.record(URI, BODY, published_at=RELEASE, first_seen_at=SEEN)
    link = FomcStatementEvidenceProvider(archive, URI, 1).evidence_link(RELEASE)
    with pytest.raises(ValueError):
        archive.record(
            URI, REVISION, published_at=published, first_seen_at=seen,
            supersedes_version_id=original.version_id,
        )
    reopened = FomcArchive(AnalyticalCatalog(archive.raw_storage_path))
    assert reopened.as_of(URI, RELEASE) == original
    assert resolve_fomc_link(reopened, link, as_of=RELEASE).summary == "Original."


def test_exact_microseconds_survive_replay_and_submicrosecond_cutoffs(archive):
    previous = RELEASE - timedelta(microseconds=1)
    original = archive.record(URI, BODY, published_at=previous, first_seen_at=SEEN)
    link = FomcStatementEvidenceProvider(archive, URI, 1).evidence_link(previous)
    release = pd.Timestamp(RELEASE)
    seen = pd.Timestamp(SEEN.replace(fold=1, microsecond=123456))
    current = archive.record(
        URI, REVISION, published_at=release, first_seen_at=seen,
        supersedes_version_id=original.version_id,
    )
    reopened = FomcArchive(AnalyticalCatalog(archive.raw_storage_path))
    assert reopened.as_of(URI, release - NS) == original
    with pytest.raises(SourceAvailabilityError, match="no matching"):
        reopened.as_of(URI, release - NS, version_id=current.version_id)
    assert reopened.as_of(URI, release) == reopened.as_of(URI, release + NS) == current
    assert current.first_seen_at - original.first_seen_at == timedelta(hours=1, microseconds=123456)
    assert resolve_fomc_link(reopened, link, as_of=release).summary == "Original."
