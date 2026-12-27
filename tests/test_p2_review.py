"""Run the review on synthetic, pinned local copies only."""

import json
import os
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from zipfile import ZipFile

import pytest
import test_p2_fomc_replay as fixture
from test_p2_fomc_replay import probe  # noqa: F401 - synthetic P1 pins

from quantos.data import AnalyticalCatalog
from quantos.data.fomc import ATTRIBUTION, LICENSE_URI, FomcArchive


@pytest.fixture
def app(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import review_p2

    return review_p2


@pytest.fixture
def body(request, monkeypatch, app):
    import verify_p1_fomc as statement

    paragraphs = list(fixture.TEXT)
    paragraphs[1] = paragraphs[1][:-1] + " at 4 to 4-1/4 percent."
    data = "".join(f"<p>{p}</p>" for p in paragraphs).encode()
    monkeypatch.setattr(fixture, "TEXT", tuple(paragraphs))
    monkeypatch.setattr(fixture, "BODY", data)
    _, path = request.getfixturevalue("probe")
    start = paragraphs[4].index(fixture.GROUP)
    control = app.controls.Reading(0, ((25, 2, start, start + len(fixture.GROUP)),))
    monkeypatch.setattr(app.controls, "P1", control)
    monkeypatch.setattr(statement, "PUBLISHED", datetime(2020, 1, 1, tzinfo=UTC))
    monkeypatch.setattr(statement, "BODY_BYTES", len(data))
    return path


@pytest.fixture
def cohort(app, tmp_path, monkeypatch):
    import evaluate_p2_dissent as evaluation

    cases, pages = [], []
    for i, case in enumerate(evaluation.COHORT):
        data = (
            f"<p>Private paragraph {i}. Inflation.</p>"
            "<p>In support of its goals, the Committee decided to lower the target range "
            "for the federal funds rate by 1/4 percentage point to 4 to 4-1/4 percent.</p>"
            "<p>Voting against this action was Avery Blue, who preferred to lower "
            "the target range for the federal funds rate by 1/2 percentage point.</p>"
        ).encode()
        cases.append(
            replace(
                case, digest=sha256(data).hexdigest(), count=3, against=(3,), decision=(2, "lower")
            )
        )
        (tmp_path / f"{case.day}.html").write_bytes(data)
        start = len("Voting against this action was ")
        text = data.decode().split("<p>")[-1].removesuffix(".</p>")
        control = app.controls.Reading(-25, ((-50, 1, start, len(text)),))
        monkeypatch.setitem(app.controls.COHORT, case.day, control)
        pages.append(
            {
                "day": case.day,
                "received": "2025-12-31T00:00:00+00:00",
                "start": 9,
                "end": len(data) + 9,
                "bytes": len(data) + 10,
            }
        )
    monkeypatch.setattr(evaluation, "COHORT", tuple(cases))
    evidence = {
        "source": ATTRIBUTION,
        "terms": LICENSE_URI,
        "commit": app.RETAINED_COMMIT,
        "pages": pages,
        "report": json.loads(json.dumps(evaluation.run(tmp_path))),
    }

    def save():
        path = tmp_path / "private-cohort"
        with ZipFile(path, "w") as z:
            z.writestr("README.txt", "Private instructions.")
            z.writestr("evidence.json", json.dumps(evidence))
            for case in cases:
                z.write(tmp_path / f"{case.day}.html", f"{case.day}.html")
        monkeypatch.setattr(app, "ZIP_BYTES", path.stat().st_size)
        monkeypatch.setattr(app, "ZIP_SHA", sha256(path.read_bytes()).hexdigest())
        return path

    return evidence, save


def test_rebuild_from_five_writes_preserves_earlier_clocks_and_failures(
    app, body, cohort, monkeypatch, capsys
):
    evidence, save = cohort
    path = save()
    original = FomcArchive.record
    writes = []

    def observe(self, *args, **kwargs):
        writes.append(Path(self.raw_storage_path))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(FomcArchive, "record", observe)
    start = datetime.now(UTC)
    assert app.main(["--cohort", str(path), "--body", str(body)]) == 0
    out, err = capsys.readouterr()
    assert not err and all(s not in out for s in ("Private", "Avery", "Green", str(body.parent)))
    assert len(writes) == 5 and all(not p.exists() for p in writes)
    result = json.loads(out)
    assert result["manual_review_required"] and result["exit_code"] == 0
    single, batch = result["body"], result["cohort"]
    assert single["status"] == batch["status"] == "verified"
    assert single["before_first_blocked"] and single["rebuild_equal"] and batch["rebuild_equal"]
    assert single["release_vote"] == {"for": 10, "against": 2}
    assert [item["change_bps"] for item in single["policy"]["positions"]] == [0, 25]
    assert len(batch["policies"]) == 4
    for policy in batch["policies"]:
        assert [p["change_bps"] for p in policy["positions"]] == [-25, -50]
        assert [p["role"] for p in policy["positions"]] == ["SUPPORTS", "CONTRADICTS"]
        assert policy["stated_reason"] is None and policy["citation_role"] == "CONTEXT"
    assert single["named_supporters"] is single["absent"] is single["stated_reason"] is None
    assert [s["coverage"] for s in batch["cutoffs"]] == ["none_visible", "partial", "complete"]
    assert [len(s["days"]) for s in batch["cutoffs"]] == [0, 1, 4]
    assert batch["metrics"] == evidence["report"]["metrics"]
    assert batch["paragraphs"] == 12 and batch["decision_matches"] == 0
    for ref, old, new in zip(
        evidence["report"]["documents"],
        batch["retained_clocks"],
        batch["failure_cases"]["documents"],
        strict=True,
    ):
        assert ref["available"] == old["available"]
        assert datetime.fromisoformat(old["available"]) < start
        assert start <= datetime.fromisoformat(new["first_seen_at"]) <= datetime.now(UTC)
        assert new["structure_misses"] == [{"id": ref["rows"][2]["id"], "paragraph": 3}]
        assert new["vote"]["groups"][0]["change_bps"] == -50


def test_changed_row_metrics_or_old_clock_invalidates_comparison(app, cohort, tmp_path):
    evidence, _ = cohort
    archive = FomcArchive(AnalyticalCatalog(tmp_path / "test.duckdb"))
    versions = [app.evaluation.ingest(archive, tmp_path, case) for case in app.evaluation.COHORT]
    result = app._project(archive, versions)
    assert len(app._compare(evidence, versions, result)) == 4
    for corrupt in ("row", "metrics", "clock"):
        changed = deepcopy(evidence)
        doc = changed["report"]["documents"][0]
        if corrupt == "row":
            doc["rows"][1]["id"] = doc["rows"][0]["id"]
        elif corrupt == "metrics":
            changed["report"]["metrics"]["keywords"]["fp"] += 1
        else:
            doc["available"] = "2025-01-01T00:00:00+00:00"
        with pytest.raises(ValueError):
            app._compare(changed, versions, result)


def test_rejects_repacked_source_oversize_and_unexpected_member_before_writing(
    app, cohort, monkeypatch
):
    evidence, save = cohort
    monkeypatch.setattr(FomcArchive, "record", lambda *a, **kw: pytest.fail("unexpected write"))
    evidence["commit"] = "0" * 40
    assert app.review(cohort=save())["exit_code"] == 1
    evidence["commit"] = app.RETAINED_COMMIT
    evidence["padding"] = "Private" * 2000
    assert app.review(cohort=save())["exit_code"] == 1
    del evidence["padding"]
    path = save()
    with ZipFile(path, "a") as z:
        z.writestr("../private.txt", "Private instructions.")
    monkeypatch.setattr(app, "ZIP_BYTES", path.stat().st_size)
    monkeypatch.setattr(app, "ZIP_SHA", sha256(path.read_bytes()).hexdigest())
    assert app.review(cohort=path)["exit_code"] == 1


def test_cold_reopen_must_use_the_same_archive_and_reject_drift(app, cohort, monkeypatch):
    _, save = cohort
    opened = []

    def drift(archive, versions):
        opened.append(archive)
        return {"rows": [len(opened)]}

    monkeypatch.setattr(app, "_project", drift)
    monkeypatch.setattr(app, "_compare", lambda *a: pytest.fail("accepted different projections"))
    result = app.review(cohort=save())
    assert result["exit_code"] == 1 and result["cohort"]["status"] == "failed"
    first, reopened = opened
    assert (
        first.catalog is not reopened.catalog
        and first.raw_storage_path == reopened.raw_storage_path
    )
    assert not Path(first.raw_storage_path).exists()


def test_missing_or_failed_inputs_do_not_replace_or_suppress_the_other_check(
    app, body, tmp_path, monkeypatch
):
    assert app.review()["exit_code"] == 2
    for path, status in (
        (None, "not_provided"),
        (tmp_path / "absent", "missing"),
        (body, "failed"),
    ):
        result = app.review(body=body, cohort=path)
        assert result["body"]["status"] == "verified"
        assert result["cohort"]["status"] == status
        assert result["exit_code"] == (1 if status == "failed" else 2)

    def fail(*args):
        raise FileNotFoundError("Private internal failure")

    monkeypatch.setattr(app.single, "_project", fail)
    result = app.review(body=body)
    assert result["exit_code"] == 1 and "Private" not in json.dumps(result)


def test_file_types_lengths_hash_and_bad_options_rejected_privately(app, body, tmp_path, capsys):
    link = tmp_path / "private-link"
    paths = [tmp_path]
    try:
        link.symlink_to(body)
    except (OSError, NotImplementedError):
        pass  # Some hosts cannot create symlinks in tests.
    else:
        paths.append(link)
    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "private-fifo"
        os.mkfifo(fifo)
        paths.append(fifo)
    for path in paths:
        assert app.review(body=path)["exit_code"] == 1
    data = body.read_bytes()
    for bad in (b"x" + data[1:], data + b"!", data[:-1]):
        body.write_bytes(bad)
        assert app.review(body=body)["exit_code"] == 1
    for args in (
        ["--body", " "],
        ["--help=Private"],
        ["--help", "--private=Private"],
        ["--cohort", "Private", "--cohort", "Private"],
        ["--coh", "Private"],
        ["--body", "Private", "--body", "Private"],
        ["--cohort"],
    ):
        assert app.main(args) == 1
        out, err = capsys.readouterr()
        assert not err and "Private" not in out and json.loads(out)["exit_code"] == 1


@pytest.mark.parametrize("mistake", ["early", "wrong_id", "wrong_span", "wrong_role", "invented"])
def test_cold_replay_agreement_alone_cannot_certify_a_wrong_policy(app, body, monkeypatch, mistake):
    original = app.policy_positions

    def altered(archive, uri, at):
        if mistake == "early":
            return {}
        result = original(archive, uri, at)
        decision, dissent = result["positions"]
        if mistake == "wrong_id":
            decision["id"] = dissent["id"]
        elif mistake == "wrong_span":
            dissent["span"][0] += 1
        elif mistake == "wrong_role":
            result["citation_role"] = "SUPPORTS"
        else:
            result["stated_reason"] = "Private"
        return result

    monkeypatch.setattr(app, "policy_positions", altered)
    result = app.review(body=body)
    assert result["exit_code"] == 1 and result["body"]["status"] == "failed"
    assert "Private" not in json.dumps(result)


def test_common_preference_error_and_erased_failures_cannot_pass_review(app, cohort, monkeypatch):
    import probe_p2_vote_groups as votes

    _, save = cohort
    path = save()
    with monkeypatch.context() as mp:
        key = next(k for k, v in votes._PREFERENCES.items() if v == ("lower", -50))
        mp.setitem(votes._PREFERENCES, key, ("raise", 50))
        assert app.review(cohort=path)["cohort"]["status"] == "failed"

    cases = app.failure_cases

    def erased(*args):
        result = cases(*args)
        for doc in result["documents"]:
            doc["structure_misses"] = []
            doc["keyword_false_positives"] = []
        return result

    monkeypatch.setattr(app, "failure_cases", erased)
    assert app.review(cohort=path)["exit_code"] == 1


def test_policy_requires_exact_fields_and_references_even_if_counts_match(app, body, tmp_path):
    archive = FomcArchive(AnalyticalCatalog(tmp_path / "copy.duckdb"))
    v = archive.record(
        app.statement.URI,
        body.read_bytes(),
        published_at=app.statement.PUBLISHED,
        first_seen_at=datetime.now(UTC),
    )
    report = app.policy_positions(archive, v.canonical_uri, v.available_at)

    def verify(candidate):
        app.controls.check_policy(
            archive, v, candidate, app.controls.P1, 2, 5, "dissent-count-only-match"
        )

    verify(report)
    for patch in (
        {"first_seen_at": "any"},
        {"references": []},
        {"source_family": "another"},
        {"free_text": "private"},
        {"query_bps": False},
    ):
        with pytest.raises(ValueError):
            verify({**report, **patch})
    for which, change in (
        (0, {"span": [-1, 99999]}),
        (0, {"paragraph": 99}),
        (1, {"direction": "lower"}),
        (1, {"voters": True}),
    ):
        altered = deepcopy(report)
        altered["positions"][which].update(change)
        with pytest.raises(ValueError):
            verify(altered)


def test_missing_at_first_check_differs_from_disappearance(app, monkeypatch, tmp_path):
    path = tmp_path / "private"
    digest = sha256(b"test").hexdigest()
    assert app._check(path, 4, digest, None) == {"status": "missing"}
    path.write_bytes(b"test")
    original = os.open

    def after_lstat(file, *args, **kwargs):
        if file == path:
            raise FileNotFoundError("private")
        return original(file, *args, **kwargs)

    monkeypatch.setattr(os, "open", after_lstat)
    assert app._check(path, 4, digest, None) == {"status": "failed", "error": "read_or_storage"}
