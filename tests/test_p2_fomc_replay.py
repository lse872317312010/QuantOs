"""Synthetic controls for the fixed, already-seen P1 retrieval demonstration."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest

from quantos.data.fomc import EXTRACTION_VERSION, FomcArchive
from quantos.learning import EvidenceRole

GROUP = (
    "Avery Blue and Blair Green, who preferred to raise the target range for the "
    "federal funds rate by 1/4 percentage point at this meeting"
)
TEXT = (
    "The Committee approved the following statement for release by a 10-2 vote.",
    "The Committee decided to maintain the target range for the federal funds rate.",
    "Private control text.",
    "Inflation remained elevated.",
    f"Voting against the monetary policy action were {GROUP}.",
)
BODY = "".join(f"<p>{p}</p>" for p in TEXT).encode()


@pytest.fixture
def probe(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import probe_p2_graphiti as loader
    import verify_p1_fomc as statement
    import verify_p1_pair as pair
    import verify_p2_fomc as probe

    digest = sha256(BODY).hexdigest()
    monkeypatch.setattr(loader, "BODY_SHA", digest)
    monkeypatch.setattr(statement, "BODY_SHA", digest)
    for n in (1, 2, 5):
        key = json.dumps([statement.URI, digest, n, EXTRACTION_VERSION]).encode()
        monkeypatch.setitem(pair.CITATIONS, n, sha256(key).hexdigest())
        monkeypatch.setitem(pair.PARAGRAPH_SHA, n, sha256(TEXT[n - 1].encode()).hexdigest())
    path = tmp_path / "private-input.txt"
    path.write_bytes(BODY)
    return probe, path


def test_joint_retrieval_boundaries_exact_citations_and_private_output(probe, capsys):
    app, path = probe
    started = datetime.now(UTC)
    assert app.main(["--body", str(path)]) == 0
    out, err = capsys.readouterr()
    assert not err and all(s not in out for s in [str(path), "Avery", "Green", *TEXT])
    assert path.read_bytes() == BODY
    result = json.loads(out)
    assert result["scope"] == "p2-fomc-development-copy"
    assert result["before_first_blocked"] and result["rebuild_equal"]
    assert result["source_families"] == 1
    assert result["clock"] == "temporary_archive_this_run"
    assert (
        started
        <= datetime.fromisoformat(result["first_seen_at"])
        <= datetime.fromisoformat(result["recorded_at"])
        <= datetime.now(UTC)
    )
    assert result["available_at"] == max(
        result["published_at"], result["first_seen_at"], result["recorded_at"]
    )
    assert result["release_vote"] == {"for": 10, "against": 2}
    assert result["decision"] == "maintain"
    assert result["alternative"] == "raise"
    assert result["count_status"] == "dissent-count-only-match"
    assert result["named_dissenters"] == 2 and result["named_supporters"] is None
    assert result["absent"] is result["stated_reason"] is None
    assert TEXT[4][slice(*result["dissent_span"])] == GROUP
    from verify_p1_pair import CITATIONS

    assert result["citations"] == {str(n): eid for n, eid in CITATIONS.items()}


@pytest.mark.parametrize("reader", ["retrieve", "cited_roll_call"])
def test_neither_query_may_expose_the_statement_a_microsecond_early(probe, monkeypatch, reader):
    app, path = probe
    original = getattr(app, reader)

    def early(*args):
        return original(*args[:-1], args[-1] + timedelta(microseconds=1))

    monkeypatch.setattr(app, reader, early)
    with pytest.raises(ValueError, match="before"):
        app.verify(path)


@pytest.mark.parametrize(
    "change", ["clock", "role", "span", "truncated", "omitted", "invented", "count"]
)
def test_roll_call_must_agree_with_the_archived_observations(probe, monkeypatch, change):
    app, path = probe
    actual = app.cited_roll_call

    def damaged(*args):
        result = actual(*args)
        if change == "omitted":
            return None
        if change == "invented":
            return replace(result, supporters=("Invented Name",))
        if change == "count":
            return replace(result, tally=replace(result.tally, votes_for=9))
        vote = result.vote
        if change == "span":
            (group,) = vote.groups
            vote = replace(vote, groups=(replace(group, span=(0, group.span[1])),))
        elif change == "truncated":
            (group,) = vote.groups
            start, end = group.span
            suffix = " at this meeting"
            shortened = replace(
                group,
                span=(start, end - len(suffix)),
                preference=group.preference.removesuffix(suffix),
            )
            vote = replace(vote, groups=(shortened,))
        elif change == "role":
            vote = replace(vote, link=replace(vote.link, role=EvidenceRole.SUPPORTS))
        else:
            later = vote.link.recorded_at + timedelta(microseconds=1)
            vote = replace(vote, link=replace(vote.link, recorded_at=later))
        return replace(result, vote=vote)

    monkeypatch.setattr(app, "cited_roll_call", damaged)
    with pytest.raises(ValueError):
        app.verify(path)


@pytest.mark.parametrize(
    "change", ["reason", "id", "revision", "cutoff", "duplicate", "background", "keywords"]
)
def test_drift_when_rebuilding_from_a_reopened_catalog_fails(probe, monkeypatch, change):
    app, path = probe
    actual = app.retrieve
    seen = []

    def drift(source, at):
        frame = actual(source, at)
        seen.append(source)
        if len(seen) == 2:
            if change == "reason":
                frame["rows"][4]["signals"]["statedReason"] = "inflation remained elevated"
            elif change == "id":
                frame["rows"][1]["id"] = frame["rows"][0]["id"]
            elif change == "keywords":
                frame["rows"][3]["keywords"] = ["invented"]
            elif change == "background":
                frame["rows"][3]["id"] = frame["rows"][4]["id"]
            elif change == "revision":
                frame["version"] = "0" * 64
            elif change == "cutoff":
                frame["cutoff"] = (at + timedelta(microseconds=1)).isoformat()
            else:
                frame["rows"].append(frame["rows"][4])
        return frame

    monkeypatch.setattr(app, "retrieve", drift)
    with pytest.raises(ValueError):
        app.verify(path)
    assert len(seen) == 2 and seen[0].catalog is not seen[1].catalog
    assert not Path(seen[0].raw_storage_path).exists()


def test_bad_input_rejected_before_record_and_cli_errors_are_private(probe, capsys, monkeypatch):
    app, path = probe
    monkeypatch.setattr(FomcArchive, "record", lambda *a, **kw: pytest.fail("unexpected write"))
    for content in [BODY + b" ", BODY.replace(b"Private", b"private")]:
        path.write_bytes(content)
        assert app.main(["--body", str(path)]) == 1
        out, err = capsys.readouterr()
        assert not out and err and str(path) not in err and "Private" not in err
    path.unlink()
    assert app.main(["--body", str(path)]) == 1
    assert str(path) not in capsys.readouterr().err
    with pytest.raises(SystemExit) as exc:
        app.main(["--body", str(path), str(path)])
    assert exc.value.code == 2 and str(path) not in capsys.readouterr().err


@pytest.mark.parametrize("change", ["missing", "duplicate"])
def test_exact_citation_set_is_required_even_if_both_reads_agree(probe, monkeypatch, change):
    app, path = probe
    review = app._review

    def incomplete(*args):
        paragraphs = review(*args)
        if change == "missing":
            return [p for p in paragraphs if p["number"] != 2]
        return [*paragraphs, paragraphs[0]]

    monkeypatch.setattr(app, "_review", incomplete)
    with pytest.raises(ValueError, match="citations"):
        app.verify(path)


def test_cli_rejects_directories_and_ambiguous_options_without_echoing_paths(probe, capsys):
    app, path = probe
    assert app.main(["--body", str(path.parent)]) == 1
    assert str(path.parent) not in capsys.readouterr().err
    for args in [[], ["--body", str(path)] * 2, ["--body", str(path), "--private", str(path)]]:
        with pytest.raises(SystemExit) as exc:
            app.main(args)
        assert exc.value.code == 2
        out, err = capsys.readouterr()
        assert not out and str(path) not in err


def test_help_argument_error_does_not_echo_private_input(probe, capsys):
    app, path = probe
    with pytest.raises(SystemExit) as exc:
        app.main([f"--help={path}"])
    assert exc.value.code == 2
    out, err = capsys.readouterr()
    assert not out and err and str(path) not in err
