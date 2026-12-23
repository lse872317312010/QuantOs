"""Only synthetic fixtures. Never put prices, statement text or review identities in reports."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest
import test_p1_stream
from test_p2_review import app, body, probe  # noqa: F401 - synthetic pinned statement

from quantos.data.fomc import FomcArchive
from quantos.decision.registration import ForecastJournal


@pytest.fixture
def sample(request, tmp_path, monkeypatch):
    fragment = request.getfixturevalue("body")
    import review_p3 as cli

    # Preserve the existing session's receipts and health. Narrow the synthetic
    # spread so the liquidity veto does not mask the stale observation.
    csv, log, saved = test_p1_stream.session(start="2021-01-01T00:00:00.000123Z")
    csv = csv.replace(",99.0,101.0,100,200,100.0,", ",99.99,100.01,100,2,101.5,")
    for frame in saved["frames"][1:]:
        frame.update(bid=99.99, ask=100.01, reference_price=101.5)
    path = test_p1_stream.bundle(cli.stream, tmp_path, monkeypatch, (csv, log, saved))
    monkeypatch.setattr(cli, "BATCH", "synthetic")
    monkeypatch.setattr(cli, "ZIP_BYTES", path.stat().st_size)
    monkeypatch.setattr(cli, "ZIP_SHA", sha256(path.read_bytes()).hexdigest())
    return cli, fragment, path


def test_stale_pair_is_an_investigation_with_real_clocks_and_no_forecast(
    sample, monkeypatch, capsys
):
    cli, fragment, stream = sample
    before = [p.read_bytes() for p in (fragment, stream)]
    writes = []
    record = FomcArchive.record

    def observe(self, *args, **kwargs):
        writes.append(Path(self.raw_storage_path))
        return record(self, *args, **kwargs)

    monkeypatch.setattr(FomcArchive, "record", observe)
    monkeypatch.setattr(ForecastJournal, "register", lambda *a: pytest.fail("unexpected write"))
    start = datetime.now(UTC)
    assert cli.main(["--body", str(fragment), "--stream", str(stream)]) == 0
    out, err = capsys.readouterr()
    assert not err and all(
        s not in out
        for s in (
            str(fragment.parent),
            "test-private-id",
            "Avery",
            "Green",
            "Private",
            "99.99",
            "101.5",
            '"summary"',
            '"decision_score"',
            '"priority_score"',
            '"confidence"',
        )
    )
    assert [p.read_bytes() for p in (fragment, stream)] == before
    assert len(writes) == 1 and not writes[0].exists()
    result = json.loads(out)
    assert result["human_review"] is result["runtime_model"] is result["runtime_prompt"] is None
    card = result["card"]
    assert card["state"] == "INVESTIGATE"
    assert card["forecast"] is card["proposal_sha256"] is None
    assert (
        start
        <= datetime.fromisoformat(card["as_of"])
        <= datetime.fromisoformat(card["draft_at"])
        <= datetime.now(UTC)
    )
    spec = card["hypothesis"]
    assert spec["horizon_seconds"] == 5 and spec["benchmark"] and spec["counterarguments"]
    assert "registered_at" not in spec
    links = spec["evidence"]
    assert [item["evidence_id"] for item in links] == [
        cli.statement.CITATIONS[n] for n in (1, 2, 5)
    ]
    assert all(e["role"] == "CONTEXT" and e["kind"] == "OBSERVATION" for e in links)
    assert all(
        start
        <= datetime.fromisoformat(e["first_seen_at"])
        <= datetime.fromisoformat(e["recorded_at"])
        == datetime.fromisoformat(card["as_of"])
        for e in links
    )
    assert [p["change_bps"] for p in result["policy"]["positions"]] == [0, 25]
    assert [p["role"] for p in result["policy"]["positions"]] == ["SUPPORTS", "CONTRADICTS"]
    market = result["market"]
    assert market["health"] == ["STALE", "STALE"]
    assert market["capture_sequence"] == 3
    assert market["capture_available_at"] == "2021-01-01T00:00:08.000123+00:00"
    assert market["csv_sha256"] == cli.stream.BATCHES[0].csv_sha


def test_inputs_must_match_exact_copies_even_when_the_other_is_missing(sample, tmp_path, capsys):
    cli, fragment, stream = sample
    assert cli.review()["exit_code"] == 2
    assert cli.review(body=fragment, stream=tmp_path / "private")["exit_code"] == 2
    for path in (fragment, stream):
        data = path.read_bytes()
        path.write_bytes(bytes([data[0] ^ 1]) + data[1:])
        result = cli.review(body=fragment, stream=stream)
        assert result["exit_code"] == 1 and "card" not in result
        only = {"body": path} if path == fragment else {"stream": path}
        assert cli.review(**only)["exit_code"] == 1
        path.write_bytes(data)
    for args in (
        ["--stream", "Private", "--stream", "Private"],
        ["--body", "Private", "--body", "Private"],
        ["--help", "Private"],
        ["--ste", "Private"],
        ["--body", " "],
    ):
        assert cli.main(args) == 1
        out, err = capsys.readouterr()
        assert not err and "Private" not in out and "card" not in json.loads(out)


@pytest.mark.parametrize("fault", ["old_snapshot", "blocked", "provider_error", "missing_warning"])
def test_bad_workspace_does_not_issue_a_card(sample, monkeypatch, fault):
    cli, fragment, stream = sample
    review = cli.AnalystReviewEngine.review
    visited = []

    def broken(self, **kwargs):
        visited.append(fault)
        ctx = kwargs["context_by_instrument"][cli.INSTRUMENT]
        snap = ctx["snapshot"]
        if fault == "old_snapshot":
            ctx["snapshot"] = replace(snap, as_of=snap.as_of - timedelta(seconds=1))
        if fault == "blocked":
            ctx["snapshot"] = replace(snap, values={**snap.values, "book.ask": 120})
        if fault == "provider_error":
            raise RuntimeError("Private file diagnostics")
        session = review(self, **kwargs)
        if fault == "missing_warning":
            (item,) = session.snapshot.candidates
            clean = replace(item, risk=replace(item.risk, warnings=()))
            return replace(session, snapshot=replace(session.snapshot, candidates=(clean,)))
        return session

    monkeypatch.setattr(cli.AnalystReviewEngine, "review", broken)
    monkeypatch.setattr(cli, "hypothesis_card", lambda *a: pytest.fail("unexpected draft"))
    result = cli.review(body=fragment, stream=stream)
    assert visited == [fault]
    assert result["exit_code"] == 1 and "card" not in result
    assert "Private" not in json.dumps(result)
