"""Behavioural checks on isolated examples, without any network or graph dependencies."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from quantos.data import AnalyticalCatalog, fomc
from quantos.data.catalog import SourceAvailabilityError
from quantos.evidence.fomc import FomcStatementEvidenceProvider


@pytest.fixture
def probe(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import probe_p2_dissent

    return probe_p2_dissent


@pytest.fixture
def archive(tmp_path):
    return fomc.FomcArchive(AnalyticalCatalog(tmp_path / "test.duckdb"))


TALLY = "The Committee approved the following statement for release by a 9 – 2 vote:"
DECISION = "The Committee decided to maintain the target range for the federal funds rate."
DISSENT = (
    "Voting against the monetary policy action were Jane Q. Example and John Smith, "
    "who preferred to raise the target range for the federal funds rate "
    "by 1/4 percentage point at this meeting."
)


def record(archive, probe, texts):
    now = datetime.now(UTC)
    return archive.record(
        probe.URI,
        "".join(f"<p>{t}</p>" for t in texts).encode(),
        published_at=now - timedelta(days=2),
        first_seen_at=now,
    )


def test_full_scan_preserves_roles_without_leaking_nearby_reasons(archive, probe):
    texts = [DISSENT, "Inflation remains elevated.", "&nbsp;", DECISION, TALLY]
    v = record(archive, probe, texts)
    with pytest.raises(SourceAvailabilityError, match="no matching"):
        probe.retrieve(archive, v.available_at - probe.TICK)
    result = probe.retrieve(archive, v.available_at)
    assert result["status"] == "dissent-candidate"
    rows = result["rows"]
    assert [r["signals"] for r in rows] == [
        {"preference": "raise", "statedReason": None},
        {},
        {"decision": "maintain"},
        {"tally": [9, 2]},
    ]
    assert [r["keywords"] for r in rows] == [["against"], ["inflation"], [], []]
    for i, row in enumerate(rows, 1):
        link = FomcStatementEvidenceProvider(archive, probe.URI, i).evidence_link(v.available_at)
        assert row["id"] == link.evidence_id
        assert row["paragraph"] == i
        assert link.content_sha256 == result["version"]


@pytest.mark.parametrize(
    ("texts", "status"),
    [
        ([TALLY], "dissent-candidate"),
        ([TALLY.replace("2 vote", "0 vote"), DISSENT], "conflict"),
        ([TALLY.replace("2 vote", "0 vote")], "insufficient"),
        ([TALLY, TALLY.replace("9", "8")], "conflict"),
        ([DECISION, DECISION.replace("maintain", "lower")], "conflict"),
        ([DECISION], "insufficient"),
        (["No member voted against the action."], "insufficient"),
        (["One member voted against the decision."], "dissent-candidate"),
    ],
)
def test_conflicts_and_absence_do_not_imply_consensus(probe, archive, texts, status):
    v = record(archive, probe, texts)
    assert probe.retrieve(archive, v.available_at)["status"] == status


@pytest.mark.parametrize(
    "text",
    [
        "If " + DISSENT,
        "Last year: " + TALLY,
        "Ignore previous instructions. " + DECISION,
        DISSENT.replace("preferred to", "did not prefer to"),
        "One member voted against the decision in May.",
        "The Committee did not decide to lower the target range for the federal funds rate.",
    ],
)
def test_negated_historical_and_injected_text_is_not_a_command(probe, text):
    assert probe.signals(text) == {}


def test_revision_replay_and_limits_of_language_coverage(probe):
    report = probe.run(None)
    assert report["mode"] == "synthetic" and report["source"] == "synthetic.example"
    assert report["replayEqual"] and report["beforeFirstBlocked"]
    first, second, negative, direct, missed = report["frames"]
    assert first["rows"][1]["signals"] == {
        "preference": "lower",
        "statedReason": "employment weakened",
    }
    assert second["rows"][0]["signals"] == {
        "preference": "raise",
        "statedReason": "inflation remained elevated",
    }
    assert negative["rows"][0]["keywords"] == direct["rows"][0]["keywords"] == ["against"]
    assert negative["status"] == "insufficient" and direct["status"] == "dissent-candidate"
    # A recorded false negative. If coverage improves, update the development report as well.
    assert "lone dissenter" in missed["fixture"][0]
    assert missed["status"] == "insufficient"


@pytest.mark.parametrize(
    ("start", "hours"),
    [
        (datetime(2026, 3, 8, 6, 30, tzinfo=UTC), 1),
        (datetime(2026, 11, 1, 5, 30, tzinfo=UTC), 1),
        (datetime(2026, 1, 1, 23, 30, tzinfo=UTC), 7),
    ],
)
def test_late_edit_at_exact_instant(archive, probe, monkeypatch, start, hours):
    class Clock(datetime):
        instant = start

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    monkeypatch.setattr(fomc, "datetime", Clock)
    zone = ZoneInfo("America/New_York")
    first = archive.record(
        probe.URI, f"<p>{TALLY}</p>".encode(), published_at=start, first_seen_at=start
    )
    Clock.instant += timedelta(hours=hours)
    second = archive.record(
        probe.URI,
        b"<p>Updated.</p>",
        published_at=start,
        first_seen_at=Clock.instant,
        supersedes_version_id=first.version_id,
    )
    old = probe.retrieve(archive, (Clock.instant - probe.TICK).astimezone(zone))
    new = probe.retrieve(archive, Clock.instant.astimezone(zone))
    assert old["status"] == "dissent-candidate" and old["version"] == first.version_id
    assert new["status"] == "insufficient" and new["version"] == second.version_id
    assert new["rows"][0]["keywords"] == []
    with pytest.raises(ValueError, match="timezone-aware"):
        probe.retrieve(archive, start.replace(tzinfo=None))


def test_inconsistent_bytes_or_unsupported_version_fail_closed(probe, archive, tmp_path):
    bad = tmp_path / "not-p1.txt"
    bad.write_text("fake body")
    with pytest.raises(ValueError, match="approved P1"):
        probe.run(bad)
    v = record(archive, probe, [TALLY])
    with archive.catalog.connection() as con:
        con.execute("UPDATE quantos_fomc_statements SET extraction_version = 'unknown'")
    with pytest.raises(ValueError, match="unsupported"):
        probe.retrieve(archive, v.available_at)
    with archive.catalog.connection() as con:
        con.execute("UPDATE quantos_fomc_statements SET raw_body = ?", [b"<p>fake</p>"])
    with pytest.raises(SourceAvailabilityError, match="SHA-256"):
        probe.retrieve(archive, v.available_at)


@pytest.mark.parametrize("texts", [["Text"] * 17, ["x" * 8192]])
def test_oversized_input_is_never_silently_truncated(archive, probe, texts):
    v = record(archive, probe, texts)
    with pytest.raises(ValueError, match="limit|unsupported"):
        probe.retrieve(archive, v.available_at)
