"""Offline controls for retrospective, cutoff-limited failure retrieval."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from quantos.data import AnalyticalCatalog, fomc
from quantos.evidence.fomc import FomcStatementEvidenceProvider, resolve_fomc_link
from quantos.learning import EvidenceLink, EvidenceRole, KnowledgeKind

NY = ZoneInfo("America/New_York")
TICK = timedelta(microseconds=1)
AT = datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
TARGET = "the target range for the federal funds rate"
LOWER = f"Cara Green, who preferred to lower {TARGET} by 1/2 percentage point"
HOLD = f"Dan Black and Eve White, who preferred no change to {TARGET}"
VOTE = (
    "Voting for the monetary policy action were Alice Blue, Chair; and Bob Gray. "
    f"Voting against this action were {LOWER}; and {HOLD}."
)
PARAGRAPHS = (
    "Inflation and employment remained in focus.",
    f"After discussion, the Committee decided to lower {TARGET}.",
    VOTE,
)


@pytest.fixture
def probe(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import p2_failure_cases

    return p2_failure_cases


@pytest.fixture
def archive(tmp_path):
    return fomc.FomcArchive(AnalyticalCatalog(tmp_path / "private-test-path.duckdb"))


def save(monkeypatch, archive, day="20250730", paragraphs=PARAGRAPHS, at=AT, parent=None):
    import evaluate_p2_dissent as evaluation

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return at.astimezone(tz)

    body = "".join(f"<p>{p}</p>" for p in paragraphs).encode()
    case = evaluation.Case(day, sha256(body).hexdigest(), len(paragraphs), (3,), (2, "lower"))
    with monkeypatch.context() as patch:
        patch.setattr(fomc, "datetime", Clock)
        version = archive.record(
            f"https://www.federalreserve.gov/newsevents/pressreleases/monetary{day}a.htm",
            body,
            published_at=datetime.strptime(day, "%Y%m%d").replace(hour=14, tzinfo=NY),
            first_seen_at=at - timedelta(hours=12),
            supersedes_version_id=parent,
        )
    return case, version


def test_failure_links_grouped_alternatives_and_rebuild(probe, archive, monkeypatch):
    case, v = save(monkeypatch, archive)
    monkeypatch.setattr(probe.evaluation, "COHORT", (case,))
    result = probe.failure_cases(archive, AT)
    assert result == probe.failure_cases(
        fomc.FomcArchive(AnalyticalCatalog(archive.raw_storage_path)), AT
    )
    assert result["scope"] == "retrospective-frozen-cohort"
    assert result["coverage"] == "complete" and result["baseline"] == probe.evaluation.BASELINE
    (doc,) = result["documents"]
    assert doc["version"] == case.digest and doc["source_family"] == v.source_family
    assert doc["published_at"] == "2025-07-30T18:00:00+00:00"
    assert doc["first_seen_at"] == v.first_seen_at.isoformat()
    assert doc["available_at"] == doc["recorded_at"] == AT.isoformat()
    links = [
        FomcStatementEvidenceProvider(archive, v.canonical_uri, n).evidence_link(AT)
        for n in (1, 2, 3)
    ]
    assert doc["keyword_false_positives"] == [{"paragraph": 1, "id": links[0].evidence_id}]
    assert doc["structure_misses"] == [{"paragraph": 3, "id": links[2].evidence_id}]
    assert doc["decision"] == {
        "paragraph": 2,
        "id": links[1].evidence_id,
        "expected": "lower",
        "matched": False,
        "candidates": [],
    }
    vote = doc["vote"]
    assert vote["id"] == links[2].evidence_id and vote["paragraph"] == 3
    assert vote["named_supporters"] == 2 and vote["named_dissenters"] == 3
    assert vote["absent"] is vote["stated_reason"] is vote["release_vote"] is None
    assert vote["count_status"] == "insufficient"
    link = EvidenceLink(
        vote["id"],
        doc["uri"],
        doc["source_family"],
        doc["version"],
        datetime.fromisoformat(doc["published_at"]),
        datetime.fromisoformat(doc["first_seen_at"]),
        datetime.fromisoformat(doc["recorded_at"]),
        KnowledgeKind(doc["citation_kind"]),
        EvidenceRole(doc["citation_role"]),
    )
    assert link == links[2]
    text = resolve_fomc_link(archive, link, as_of=AT).summary
    assert [text[slice(*g["span"])] for g in vote["groups"]] == [LOWER, HOLD]
    assert [(g["voters"], g["direction"], g["change_bps"]) for g in vote["groups"]] == [
        (1, "lower", -50),
        (2, "maintain", 0),
    ]
    output = json.dumps(result, allow_nan=False)
    assert json.loads(output) == result
    assert all(s not in output for s in ("private-test-path", "Alice", "Green", "Eve", *PARAGRAPHS))


@pytest.mark.parametrize(
    "first,gap",
    [
        (AT, timedelta(hours=1)),  # Same local wall time, distinct folds.
        (datetime(2026, 3, 8, 6, 59, 59, 999999, tzinfo=UTC), TICK),  # Spring transition.
    ],
)
def test_missing_and_late_input_never_reveals_future_labels_or_keys(
    probe, archive, monkeypatch, first, gap
):
    later = first + gap
    december, v = save(monkeypatch, archive, day="20251210", at=first)
    july, _ = save(monkeypatch, archive, paragraphs=(*PARAGRAPHS, "Private."), at=later)
    monkeypatch.setattr(probe.evaluation, "COHORT", (july, december))
    before = probe.failure_cases(archive, first - TICK)
    assert not before["documents"] and before["coverage"] == "none_visible"
    assert all(c.day not in json.dumps(before) for c in (july, december))
    partial = probe.failure_cases(archive, first.astimezone(NY))
    assert partial["coverage"] == "partial" and partial["cutoff"] == first.isoformat()
    (doc,) = partial["documents"]
    assert doc["day"] == december.day and doc["version"] == v.version_id
    assert all(s not in json.dumps(partial) for s in (july.day, july.digest, later.isoformat()))
    complete = probe.failure_cases(archive, later.astimezone(NY))
    assert [d["day"] for d in complete["documents"]] == [july.day, december.day]
    assert len({d["vote"]["id"] for d in complete["documents"]}) == 2
    with pytest.raises(ValueError):
        probe.failure_cases(archive, first.replace(tzinfo=None))


def test_current_revision_cannot_borrow_fixed_original_labels(probe, archive, monkeypatch):
    case, v = save(monkeypatch, archive)
    monkeypatch.setattr(probe.evaluation, "COHORT", (case,))
    original = probe.failure_cases(archive, AT)
    save(monkeypatch, archive, paragraphs=("Revised.",), at=AT + TICK, parent=v.version_id)
    assert probe.failure_cases(archive, AT) == original
    with pytest.raises(ValueError, match="revision"):
        probe.failure_cases(archive, AT + TICK)


def test_frozen_hits_and_disclosed_absence_are_kept_separate(probe, archive, monkeypatch):
    text = (
        "The Committee approved the following statement for release by a 2-3 vote.",
        f"The Committee decided to lower {TARGET}.",
        VOTE + " Absent and not voting was Fred Brown.",
    )
    case, _ = save(monkeypatch, archive, paragraphs=text)
    monkeypatch.setattr(probe.evaluation, "COHORT", (case,))
    (doc,) = probe.failure_cases(archive, AT)["documents"]
    decision = doc["decision"]
    assert decision["matched"] and decision["candidates"] == [
        {"paragraph": 2, "id": decision["id"], "direction": "lower"}
    ]
    vote = doc["vote"]
    assert vote["absent"] == 1 and vote["count_status"] == "named-counts-match"
    assert vote["release_vote"]["paragraph"] == 1
    assert vote["release_vote"]["against"] == 3
    assert vote["release_vote"]["id"] != vote["id"]
    assert "Fred" not in json.dumps(doc)


@pytest.mark.parametrize(
    "paragraphs,status",
    [
        (("Context.", "Decision.", "A minority dissented."), "insufficient"),
        (
            (
                "The Committee approved the following statement for release by a 2-1 vote.",
                "Decision.",
                VOTE,
            ),
            "conflict",
        ),
    ],
)
def test_abstention_never_becomes_unanimity(probe, archive, monkeypatch, paragraphs, status):
    case, _ = save(monkeypatch, archive, paragraphs=paragraphs)
    monkeypatch.setattr(probe.evaluation, "COHORT", (case,))
    (doc,) = probe.failure_cases(archive, AT)["documents"]
    assert doc["structure_misses"][0]["paragraph"] == 3
    vote = doc["vote"]
    assert vote["count_status"] == status
    assert vote["groups"] is vote["release_vote"] is vote["named_dissenters"] is None


@pytest.mark.parametrize("fault", ["digest", "baseline", "corrupt", "oversize", "id", "count"])
def test_no_partial_result_on_invalid_input(probe, archive, monkeypatch, fault):
    paragraphs = (*PARAGRAPHS, "x" * 8192) if fault == "oversize" else PARAGRAPHS
    case, _ = save(monkeypatch, archive, paragraphs=paragraphs)
    if fault == "digest":
        case = replace(case, digest="0" * 64)
    if fault == "count":
        case = replace(case, count=9)
    if fault == "corrupt":
        with archive.catalog.connection() as con:
            con.execute("UPDATE quantos_fomc_statements SET raw_body = ?", [b"<p>Changed.</p>"])
    if fault == "baseline":
        monkeypatch.setattr(probe.evaluation, "BASELINE", "0" * 64)
    if fault == "id":
        original = probe.evaluation.project

        def damaged(*args):
            rows = original(*args)
            rows[0]["id"] = rows[2]["id"]
            return rows

        monkeypatch.setattr(probe.evaluation, "project", damaged)
    monkeypatch.setattr(probe.evaluation, "COHORT", (case,))
    with pytest.raises(ValueError):
        probe.failure_cases(archive, AT)


@pytest.mark.parametrize("other_document", [False, True])
def test_original_superseded_during_projection_is_not_returned(
    probe, archive, monkeypatch, other_document
):
    case, version = save(monkeypatch, archive)
    cases = (case,)
    last = version
    if other_document:
        other, last = save(monkeypatch, archive, day="20251210")
        cases = (case, other)
    monkeypatch.setattr(probe.evaluation, "COHORT", cases)
    project = probe.evaluation.project

    def correct_after_read(source, current):
        rows = project(source, current)
        if current == last:
            save(
                monkeypatch,
                archive,
                paragraphs=("Revised.",),
                at=AT + TICK,
                parent=version.version_id,
            )
        return rows

    monkeypatch.setattr(probe.evaluation, "project", correct_after_read)
    with pytest.raises(ValueError, match="revision"):
        probe.failure_cases(archive, AT + TICK)


def test_wrong_resolved_paragraph_with_the_same_text_fails(probe, archive, monkeypatch):
    case, _ = save(monkeypatch, archive)
    monkeypatch.setattr(probe.evaluation, "COHORT", (case,))

    def wrong_metadata(*args, **kwargs):
        evidence = resolve_fomc_link(*args, **kwargs)
        return replace(evidence, metadata={**evidence.metadata, "paragraph_number": 3})

    monkeypatch.setattr(probe, "resolve_fomc_link", wrong_metadata)
    with pytest.raises(ValueError, match="citation"):
        probe.failure_cases(archive, AT)


def test_only_cited_complete_groups_can_produce_redacted_changes(probe):
    from probe_p2_vote_groups import cited_preference, parse_groups

    group, other = parse_groups(VOTE)
    choice = cited_preference(group, VOTE)
    assert choice == {
        "direction": "lower",
        "change_bps": -50,
        "voters": 1,
        "span": list(group.span),
    }
    assert cited_preference(other, VOTE)["change_bps"] == 0
    for invalid in [
        replace(group, span=(0, -1)),
        replace(group, span=other.span),
        replace(group, span=None),
        replace(group, span=tuple(map(float, group.span))),
        replace(group, voters=other.voters),
        replace(group, preference=other.preference),
    ]:
        with pytest.raises(ValueError):
            cited_preference(invalid, VOTE)
    for text in [VOTE[:-1], "Unknown.", "Affirmed. " + VOTE]:
        with pytest.raises(ValueError):
            cited_preference(group, text)


def test_one_recognized_preference_has_no_invented_supporters(probe, archive, monkeypatch):
    paragraph = (
        "Voting against the monetary policy action was Cara Green, who preferred "
        f"to raise {TARGET} by 1/4 percentage point at this meeting."
    )
    case, _ = save(monkeypatch, archive, paragraphs=(*PARAGRAPHS[:2], paragraph))
    monkeypatch.setattr(probe.evaluation, "COHORT", (case,))
    (doc,) = probe.failure_cases(archive, AT)["documents"]
    assert not doc["structure_misses"]
    assert doc["vote"]["named_supporters"] is None
    assert doc["vote"]["groups"][0]["change_bps"] == 25
