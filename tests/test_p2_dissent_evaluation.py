"""No real statement or network required. Labels never reach the frozen detectors."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest


@pytest.fixture
def evaluation(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import evaluate_p2_dissent

    return evaluate_p2_dissent


def example(evaluation, folder, day, paragraphs, against, decision):
    body = "".join(f"<p>{p}</p>" for p in paragraphs).encode()
    (folder / f"{day}.html").write_bytes(body)
    return evaluation.Case(day, sha256(body).hexdigest(), len(paragraphs), against, decision)


def test_replay_and_per_paragraph_scoring(evaluation, tmp_path, monkeypatch):
    decision = "The Committee decided to maintain the target range for the federal funds rate."
    short = "One member voted against the decision."
    first = example(
        evaluation,
        tmp_path,
        "20200701",
        [
            "Inflation rose.",
            decision,
            short,
            "No member voted against the action.",
        ],
        (3,),
        (2, "maintain"),
    )
    second = example(
        evaluation,
        tmp_path,
        "20201201",
        [
            "An unusual decision.",
            "One dissenter.",
            short,
        ],
        (2, 3),
        (1, "lower"),
    )
    monkeypatch.setattr(evaluation, "COHORT", (first, second))
    result = evaluation.run(tmp_path)
    assert result["beforeFirstBlocked"] and result["replayEqual"]
    summer, winter = result["documents"]
    assert summer["published"].endswith("T18:00:00+00:00")
    assert winter["published"].endswith("T19:00:00+00:00")
    for doc in (summer, winter):
        assert doc["published"] < doc["seen"] <= doc["recorded"] == doc["available"]
        assert doc["sha256"] in {first.digest, second.digest}
    assert summer["rows"][2]["id"] != winter["rows"][2]["id"]
    assert summer["decisionMatch"] and not winter["decisionMatch"]
    assert result["decisionMatches"] == 1
    assert result["metrics"] == {
        "keywords": {"tp": 2, "fp": 2, "fn": 1, "tn": 2, "precision": 0.5, "recall": 2 / 3},
        "structure": {"tp": 2, "fp": 0, "fn": 1, "tn": 4, "precision": 1, "recall": 2 / 3},
    }


def test_score_keeps_abstentions_and_rejects_partial_results(evaluation):
    case = evaluation.COHORT[0]
    rows = [
        {"paragraph": i, "keywords": False, "structure": False} for i in range(1, case.count + 1)
    ]
    abstain = evaluation.score([rows], (case,))["structure"]
    assert abstain["precision"] is None and abstain["recall"] == 0 and abstain["fn"] == 1
    assert evaluation.score([rows], (replace(case, against=()),))["keywords"]["recall"] is None
    with pytest.raises(ValueError):
        evaluation.score([rows], evaluation.COHORT)
    with pytest.raises(ValueError, match="duplicate statement"):
        evaluation.score([rows, rows], (case, case))
    for bad in (rows[:-1], [rows[1], *rows[1:]], rows[::-1]):
        with pytest.raises(ValueError, match="paragraph set"):
            evaluation.score([bad], (case,))


def test_wrong_missing_or_oversize_material_never_yields_a_partial_score(
    evaluation, monkeypatch, tmp_path
):
    case = example(evaluation, tmp_path, "20200701", ["Test."], (), (1, "lower"))
    monkeypatch.setattr(evaluation, "COHORT", (case,))
    path = tmp_path / f"{case.day}.html"
    for body in (b"<p>Test!</p>", b"x" * (evaluation.frozen.MAX_BYTES + 1)):
        path.write_bytes(body)
        with pytest.raises(ValueError, match="unexpected statement body"):
            evaluation.run(tmp_path)
    path.unlink()
    with pytest.raises(FileNotFoundError):
        evaluation.run(tmp_path)
    monkeypatch.setattr(evaluation, "BASELINE", "0" * 64)
    with pytest.raises(ValueError, match="baseline changed"):
        evaluation.run(tmp_path)
