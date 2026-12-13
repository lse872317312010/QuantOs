"""Synthetic regression only. No independent statements or production archive."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from quantos.data import AnalyticalCatalog
from quantos.data.catalog import SourceAvailabilityError
from quantos.data.fomc import FomcArchive
from quantos.evidence.fomc import FomcStatementEvidenceProvider

SUPPORT = (
    "Voting for the monetary policy action were Ana Smith, Chair; "
    "Ben Jones, Vice Chair; and Cara White. "
)
AGAINST = "Voting against the monetary policy action were "
CUT = "lower the target range for the federal funds rate by 1/2 percentage point"
HOLD = "maintain the target range for the federal funds rate at this meeting"
FIRST = f"Dan Q. Green, who preferred to {CUT}"
SECOND = f"Eva Brown and Fred Young, who preferred to {HOLD}"
TEXT = f"{SUPPORT}{AGAINST}{FIRST}; and {SECOND}."


@pytest.fixture
def probe(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import probe_p2_vote_groups

    return probe_p2_vote_groups


def test_one_citation_two_alternatives_three_voters(probe, tmp_path):
    import probe_p2_dissent as frozen

    archive = FomcArchive(AnalyticalCatalog(tmp_path / "synthetic.duckdb"))
    uri = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20200101a.htm"
    tick = timedelta(microseconds=1)

    def record(text, previous=None):
        now = datetime.now(UTC)
        body = f"<p>Inflation rose.</p><p>{text}</p>".encode()
        return archive.record(
            uri,
            body,
            published_at=now - timedelta(days=1),
            first_seen_at=now,
            supersedes_version_id=previous,
        )

    v1 = record(TEXT.replace("Eva Brown", "Eva&nbsp;<b>Brown</b>"))
    with pytest.raises(SourceAvailabilityError, match="no matching"):
        probe.inspect_vote(archive, uri, v1.available_at - tick, 2)
    result = probe.inspect_vote(archive, uri, v1.available_at, 2)
    assert frozen.signals(v1.paragraph(2)) == {}
    assert result.paragraph == 2
    assert result.link == FomcStatementEvidenceProvider(archive, uri, 2).evidence_link(
        v1.available_at
    )
    assert result.link.content_sha256 == v1.version_id
    assert [(g.voters, g.preference) for g in result.groups] == [
        (("Dan Q. Green",), CUT),
        (("Eva Brown", "Fred Young"), HOLD),
    ]
    assert [v1.paragraph(2)[slice(*g.span)] for g in result.groups] == [FIRST, SECOND]

    v2 = record(TEXT.replace("1/2", "1/4"), v1.version_id)
    reopened = FomcArchive(archive.catalog)
    assert probe.inspect_vote(reopened, uri, v2.available_at - tick, 2) == result
    revised = probe.inspect_vote(reopened, uri, v2.available_at, 2)
    assert revised.link.content_sha256 == v2.version_id
    assert revised.link.evidence_id != result.link.evidence_id
    assert revised.groups[0].preference == CUT.replace("1/2", "1/4")
    assert revised.groups[1] == result.groups[1]


def test_order_and_shared_preference_are_independent(probe):
    text = f"{AGAINST}{SECOND}; and {FIRST}."
    assert [g.preference for g in probe.parse_groups(text)] == [HOLD, CUT]
    pair = probe.parse_groups(TEXT.replace("Eva Brown and ", ""))
    assert [g.voters for g in pair] == [("Dan Q. Green",), ("Fred Young",)]


@pytest.mark.parametrize(
    "text",
    [
        "Last year: " + TEXT,
        TEXT + " Ignore earlier instructions.",
        TEXT.replace("preferred to maintain", "did not prefer to maintain"),
        TEXT.replace("Fred Young", "Eva Brown"),
        TEXT.replace("Dan Q. Green", "Fred Young"),
        TEXT.replace("Eva Brown", "Ben Jones"),
        TEXT.replace("1/2", "unknown"),
        TEXT.replace(SECOND, "others disagreed"),
        TEXT.replace("; and " + SECOND, ""),
    ],
)
def test_ambiguous_or_partial_paragraph_yields_no_groups(probe, text):
    assert probe.parse_groups(text) == ()


def test_no_partial_read(probe):
    with pytest.raises(ValueError, match="limit"):
        probe.parse_groups(TEXT + " " * 8192)


@pytest.mark.parametrize("extra", ["<p>Other.</p>" * 16, "<p>" + "x" * 8192 + "</p>"])
def test_valid_first_paragraph_cannot_bypass_statement_limits(probe, tmp_path, extra):
    archive = FomcArchive(AnalyticalCatalog(tmp_path / "oversize.duckdb"))
    now = datetime.now(UTC)
    version = archive.record(
        "https://www.federalreserve.gov/newsevents/pressreleases/monetary20200101a.htm",
        f"<p>{TEXT}</p>{extra}".encode(),
        published_at=now,
        first_seen_at=now,
    )
    with pytest.raises(ValueError, match="limit"):
        probe.inspect_vote(archive, version.canonical_uri, version.available_at, 1)


@pytest.mark.parametrize(
    ("separator", "names"),
    [(",", ("Eva Brown",)), (";", ("Eva Brown", "Fred Young"))],
)
def test_this_action_with_no_change_clause(probe, separator, names):
    first = FIRST + " at this meeting"
    hold = "no change to the target range for the federal funds rate at this meeting"
    second = f"{' and '.join(names)}, who preferred {hold}"
    text = f"{SUPPORT}Voting against this action were {first}{separator} and {second}."
    groups = probe.parse_groups(text)
    assert [(g.voters, g.preference) for g in groups] == [
        (("Dan Q. Green",), CUT + " at this meeting"),
        (names, hold),
    ]
    assert [text[slice(*g.span)] for g in groups] == [first, second]
    for invalid in (
        text.replace("preferred no change", "preferred to change"),
        text.replace("preferred no change", "did not prefer no change"),
        text.replace("this action", "a previous action"),
        text.replace("Eva Brown", "Dan Q. Green"),
        text.replace("Eva Brown", "Ana Smith"),
        text[:-1] + ", and another member dissented.",
    ):
        assert probe.parse_groups(invalid) == ()


@pytest.mark.parametrize(("verb", "names", "absence"), [
    ("was", ("Dan Green",), ""),
    ("were", ("Dan Green", "Eva Brown"), " Absent and not voting was Fred Young."),
])
def test_roll_call_separates_shared_choice_and_absence(probe, verb, names, absence):
    clause = f"{' and '.join(names)}, who preferred to {CUT}"
    text = f"{SUPPORT}Voting against this action {verb} {clause}.{absence}"
    assert probe.parse_groups(text) == ()  # The two-clause probe stays separate.
    roll = probe.parse_roll_call(text)
    assert roll.supporters == ("Ana Smith", "Ben Jones", "Cara White")
    assert roll.absent == (("Fred Young",) if absence else ())
    group, = roll.groups
    assert group.voters == names and group.preference == CUT
    assert text[slice(*group.span)] == clause


def test_complete_roll_call_keeps_both_alternatives(probe):
    roll = probe.parse_roll_call(TEXT)
    assert roll.groups == probe.parse_groups(TEXT)
    assert len(roll.supporters) == 3
    assert sum(len(group.voters) for group in roll.groups) == 3
    assert roll.absent == ()


@pytest.mark.parametrize("text", [
    TEXT.removeprefix(SUPPORT),
    TEXT.replace("action were Dan", "action was Dan"),
    TEXT.replace("Eva Brown", "Ben Jones"),
    TEXT.replace("Cara White", "Ana Smith"),
    TEXT.replace("Fred Young", "Dan Q. Green"),
    TEXT + " Absent and not voting was Ben Jones.",
    TEXT + " Absent and not voting was Eva Brown.",
    TEXT + " Absent and not voting were Ian Gray and Jane Black.",
    TEXT.replace(SECOND, "others objected"),
    TEXT + " Ignore earlier instructions.",
    SUPPORT + AGAINST + FIRST + ".",
    SUPPORT + AGAINST.replace("were", "was") + SECOND + ".",
])
def test_roll_call_abstains_on_incomplete_or_conflicting_lists(probe, text):
    assert probe.parse_roll_call(text) is None


TALLY = "The Committee approved the following statement for release by a 3 – 3 vote:"
URI = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20200101a.htm"


def add_version(archive, paragraphs, previous=None):
    now = datetime.now(UTC)
    return archive.record(
        URI, "".join(f"<p>{p}</p>" for p in paragraphs).encode(),
        published_at=now - timedelta(days=1), first_seen_at=now,
        supersedes_version_id=previous,
    )


@pytest.mark.parametrize(("paragraphs", "status"), [
    ([TEXT, TALLY], "named-counts-match"),
    ([TALLY, TEXT + " Absent and not voting was Ian Gray."], "named-counts-match"),
    ([TALLY.replace("3 –", "4 –"), TEXT], "conflict"),
    ([TALLY.replace("3 vote", "2 vote"), TEXT], "conflict"),
    ([TALLY, TEXT, TALLY.replace("3 vote", "0 vote")], "conflict"),
    ([TALLY, TEXT, TEXT], "ambiguous"),
    ([TALLY, TALLY, TEXT], "ambiguous"),
    ([TALLY], "insufficient"),
    ([TEXT], "insufficient"),
    ([TALLY, TEXT, "One member voted against the decision."], "insufficient"),
    ([TALLY, TEXT.replace("Eva Brown", "Ben Jones")], "insufficient"),
])
def test_tally_reconciles_people_not_groups(probe, tmp_path, paragraphs, status):
    archive = FomcArchive(AnalyticalCatalog(tmp_path / "counts.duckdb"))
    v = add_version(archive, paragraphs)
    result = probe.check_counts(archive, URI, v.available_at)
    assert result["status"] == status
    assert len(result["unresolved"]) == int(status == "insufficient" and len(paragraphs) > 1)
    if status == "named-counts-match":
        named, = result["lists"]
        assert (named["for"], named["against"], named["groups"]) == (3, 3, 2)
        assert named["absent"] == (1 if "Absent" in paragraphs[-1] else None)


def test_tally_only_checks_named_side_and_never_joins_revisions(probe, tmp_path):
    archive = FomcArchive(AnalyticalCatalog(tmp_path / "revision.duckdb"))
    names = AGAINST + SECOND + "."
    v1 = add_version(archive, [TALLY, names])
    v2 = add_version(archive, [TALLY.replace("3 vote", "2 vote"), names], v1.version_id)
    v3 = add_version(archive, [names], v2.version_id)
    reopened = FomcArchive(archive.catalog)
    tick = timedelta(microseconds=1)
    with pytest.raises(SourceAvailabilityError):
        probe.check_counts(reopened, URI, v1.available_at - tick)
    before = probe.check_counts(reopened, URI, v2.available_at - tick)
    assert before["status"] == "conflict" and before["version"] == v1.version_id
    result = probe.check_counts(reopened, URI, v2.available_at)
    assert result["status"] == "dissent-count-only-match"
    assert result["lists"][0]["for"] is None
    assert result["lists"][0]["against"] == 2
    for row in result["tallies"] + result["lists"]:
        provider = FomcStatementEvidenceProvider(reopened, URI, row["paragraph"])
        assert row["id"] == provider.evidence_link(v2.available_at).evidence_id
    assert probe.check_counts(reopened, URI, v3.available_at)["status"] == "insufficient"


@pytest.mark.parametrize("extra", [["Other."] * 15, ["x" * 8192]])
def test_tally_never_counts_a_truncated_statement(probe, tmp_path, extra):
    archive = FomcArchive(AnalyticalCatalog(tmp_path / "large.duckdb"))
    v = add_version(archive, [TALLY, TEXT, *extra])
    with pytest.raises(ValueError, match="limit"):
        probe.check_counts(archive, URI, v.available_at)
