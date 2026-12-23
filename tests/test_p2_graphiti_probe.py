"""Exercise the probe's independent archive checks without installing a graph in CI."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from quantos.data import AnalyticalCatalog, fomc
from quantos.data.catalog import SourceAvailabilityError


@pytest.fixture
def probe(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import probe_p2_graphiti
    return probe_p2_graphiti


@pytest.fixture
def sample(tmp_path, monkeypatch, probe):
    # Equal wall clock at the two UTC instants during New York's repeated hour.
    class Clock(datetime):
        now_at = datetime(2026, 11, 1, 5, 15, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.now_at.astimezone(tz)

    monkeypatch.setattr(fomc, "datetime", Clock)
    monkeypatch.setattr(probe, "datetime", Clock)
    archive = fomc.FomcArchive(AnalyticalCatalog(tmp_path / "fixture.duckdb"))
    record = archive.record

    def record_then_advance(*args, **kwargs):
        result = record(*args, **kwargs)
        Clock.now_at += timedelta(hours=1)
        return result

    monkeypatch.setattr(archive, "record", record_then_advance)
    versions, roles = probe.load_inputs(archive, None)
    items = probe.citations(archive, versions, roles)
    edges = [
        SimpleNamespace(
            uuid=key, name=role.value, source_node_uuid=probe.GROUP,
            target_node_uuid=key, group_id=probe.GROUP,
            created_at=link.available_at, valid_at=link.published_at,
            fact=f"paragraph-{number}", expired_at=None, invalid_at=None,
            attributes={
                "version_id": link.content_sha256, "family": link.source_family,
                "source_uuid": probe.GROUP, "target_uuid": key,
            },
        )
        for key, (link, number, role) in items.items()
    ]
    return archive, versions, items, edges


def test_late_conflict_and_revision_resolve_to_one_source_at_fold(probe, sample):
    archive, (first, second), items, edges = sample
    eastern = ZoneInfo("America/New_York")
    before = first.available_at.astimezone(eastern)
    after = second.available_at.astimezone(eastern)
    assert before.fold == 0 and after.fold == 1
    assert probe.verified_hits(archive, items, [], first.available_at - probe.TICK) == []
    with pytest.raises(ValueError, match="timezone-aware"):
        probe.verified_hits(archive, items, edges, after.replace(tzinfo=None))
    original = probe.verified_hits(archive, items, edges[:2], before)
    assert [h["role"] for h in original] == ["SUPPORTS", "CONTRADICTS"]
    assert {h["family"] for h in original} == {fomc.SOURCE_FAMILY}
    assert probe.verified_hits(archive, items, edges[:2], second.available_at - probe.TICK) == original
    corrected = probe.verified_hits(archive, items, list(reversed(edges)), after)
    assert [h["role"] for h in corrected] == ["CONTEXT", "CONTRADICTS"]
    assert {h["version"] for h in corrected} == {second.version_id}
    assert not {h["id"] for h in original} & {h["id"] for h in corrected}


def test_premature_incomplete_and_duplicate_graph_sets_are_rejected(probe, sample):
    archive, versions, items, edges = sample
    at = versions[0].available_at
    for wrong in [edges, edges[:1], [edges[0], edges[0]]]:
        with pytest.raises(ValueError, match="premature"):
            probe.verified_hits(archive, items, wrong, at)


@pytest.mark.parametrize("attribute", ["name", "target_node_uuid", "group_id", "family", "fact", "invalid_at"])
def test_graph_cannot_relabel_evidence(probe, sample, attribute):
    archive, versions, items, edges = sample
    if attribute == "family":
        edges[1].attributes["family"] = "unrelated"
    else:
        setattr(edges[1], attribute, "SUPPORTS")
    with pytest.raises(ValueError, match="inconsistent"):
        probe.verified_hits(archive, items, edges, versions[-1].available_at)


def test_projection_cannot_replace_corrupt_archive(probe, sample):
    archive, versions, items, edges = sample
    with archive.catalog.connection() as con:
        con.execute("UPDATE quantos_fomc_statements SET raw_body = ? WHERE revision = 2", [b"x"])
    with pytest.raises(SourceAvailabilityError, match="SHA-256"):
        probe.verified_hits(archive, items, edges, versions[-1].available_at)


def test_unapproved_body_is_rejected_before_write(tmp_path, probe):
    path = tmp_path / "unapproved.txt"
    path.write_bytes(b"<p>Not the approved input.</p>")
    with pytest.raises(ValueError, match="approved"):
        probe.load_inputs(None, path)
