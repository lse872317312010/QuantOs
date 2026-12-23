"""Offline report tests, reusing the standalone checkers' synthetic inputs only."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_p1_fomc import BODY
from test_p1_fomc import probe as body_pins  # noqa: F401 - synthetic paragraph pins
from test_p1_pair import page, pair, probe  # noqa: F401 - synthetic historical pair and page
from test_p1_stream import bundle, session


@pytest.fixture(autouse=True)
def tool(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import review_p1

    return review_p1


def run(tool, capsys, code, *args):
    assert tool.main([str(arg) for arg in args]) == code
    out = capsys.readouterr()
    assert not out.err
    assert all(str(arg) not in out.out for arg in args if isinstance(arg, Path))
    for sensitive in ("private", "Fixture", "A & B", "test-private-id", "bid", "reference_price"):
        assert sensitive not in out.out
    result = json.loads(out.out)
    assert datetime.fromisoformat(result["review_started_at_utc"]).tzinfo == UTC
    assert result["exit_code"] == code
    assert result["supplements_replace_originals"] is False
    assert "facts_against_source" in result["manual_review_pending"]
    assert "monetary_cost" in result["unmeasured"]
    return result


def test_no_default_originals_even_in_an_archive_directory(tool, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "statements.duckdb").touch()
    (tmp_path / "live_snapshot.csv").touch()
    monkeypatch.setattr(tool.verify_p1_pair, "measured_replay", lambda *a, **kw: pytest.fail())
    monkeypatch.setattr(tool, "perf_counter_ns", iter([11, 27]).__next__)
    monkeypatch.setattr(tool, "process_time_ns", iter([10, 50]).__next__)
    result = run(tool, capsys, 2)
    assert all(result[k]["status"] == "not_provided" for k in ("originals", "body", "streams"))
    assert result["elapsed_ns"] == 16 and result["process_cpu_ns"] == 40


@pytest.mark.usefixtures("page")
def test_pair_is_sufficient_for_machine_checks_and_page_is_opt_in(tool, tmp_path, capsys):
    args = ("--originals", tmp_path)
    result = run(tool, capsys, 0, *args)
    assert result["originals"] == {
        "status": "verified",
        "as_of": tool.verify_p1_pair.CUTOFF.isoformat(),
        "body_sha256": tool.verify_p1_pair.BODY_SHA,
        "paragraphs": [1, 2, 5],
        "page_checked": False,
        "statement_clocks": {
            "published_at": tool.verify_p1_pair.PUBLISHED.isoformat(),
            "first_seen_at": tool.verify_p1_pair.SEEN.isoformat(),
            "recorded_at": tool.verify_p1_pair.RECORDED.isoformat(),
            "available_at": tool.verify_p1_pair.RECORDED.isoformat(),
        },
        "market": {
            "csv_sha256": tool.verify_p1_pair.CSV_SHA,
            "capture": tool.verify_p1_pair.CAPTURE.isoformat(),
            "capture_sequence": 1,
            "fixed_input_after_30s": ["STALE", "STALE"],
        },
    }
    assert result["streams"]["status"] == result["body"]["status"] == "not_provided"
    assert run(tool, capsys, 0, *args, "--check-page")["originals"]["page_checked"]
    (tmp_path / "statement.html").unlink()
    assert run(tool, capsys, 2, *args, "--check-page")["originals"] == {
        "status": "missing",
        "missing": ["statement.html"],
    }
    missing = run(tool, capsys, 1, *args, "--stream", tmp_path / "missing.zip")
    assert missing["originals"]["status"] == "verified"
    assert missing["streams"]["inputs"] == [{"status": "missing"}]
    (tmp_path / "live_snapshot.csv").write_bytes(b"private substitute")
    assert run(tool, capsys, 1, *args)["originals"]["status"] == "failed"


@pytest.mark.usefixtures("body_pins")
def test_body_and_renamed_session_cannot_replace_missing_pair(tool, tmp_path, monkeypatch, capsys):
    body = tmp_path / "private-body"
    body.write_bytes(BODY)
    path = bundle(tool.verify_p1_stream, tmp_path, monkeypatch, session())
    renamed = tmp_path / "private-copy.zip"
    renamed.write_bytes(path.read_bytes())
    result = run(
        tool,
        capsys,
        2,
        "--originals",
        tmp_path,
        "--body",
        body,
        "--stream",
        path,
        "--stream",
        renamed,
    )
    assert result["originals"] == {
        "status": "missing",
        "missing": ["statements.duckdb", "live_snapshot.csv"],
    }
    assert result["body"]["status"] == "verified" and result["body"]["paragraphs"] == [1, 2, 5]
    streams = result["streams"]
    assert [i["status"] for i in streams["inputs"]] == ["verified", "duplicate"]
    assert streams["verified_batches"] == streams["duplicates"] == 1
    assert streams["totals"] == {"rows": 3, "cutoffs": 5, "pings": 1}
    assert streams["observed_health"] == {"HEALTHY/HEALTHY": 2, "STALE/HEALTHY": 1}
    assert streams["inputs"][0]["accepted_callbacks"] == {"book": 2, "reference": 6}


def test_failed_copy_of_verified_batch_is_checked_and_later_inputs_continue(
    tool,
    tmp_path,
    monkeypatch,
    capsys,
):
    checker = tool.verify_p1_stream
    valid = bundle(checker, tmp_path, monkeypatch, session(counts=False))
    valid = valid.rename(tmp_path / "private-good.zip")
    data = session(counts=False)
    data[2]["frames"][1]["bid"] = 12345
    invalid = bundle(checker, tmp_path, monkeypatch, data, pin=False)
    result = run(
        tool,
        capsys,
        1,
        "--body",
        tmp_path / "missing",
        "--stream",
        valid,
        "--stream",
        invalid,
        "--stream",
        valid,
    )
    assert result["body"]["status"] == "missing"
    streams = result["streams"]
    assert streams["status"] == "failed" and streams["failed"] == 1
    assert [i["status"] for i in streams["inputs"]] == ["verified", "failed", "duplicate"]
    assert streams["inputs"][0]["accepted_callbacks"] is None
    assert streams["totals"] == {"rows": 3, "cutoffs": 5, "pings": 1}


def test_private_diagnostics_are_isolated_and_missing_names_are_restricted(
    tool,
    tmp_path,
    monkeypatch,
    capsys,
):
    path = tmp_path / "private-input"
    path.write_bytes(b"private excerpt")
    error = {"type": "MissingOriginals", "missing": [str(path), "live_snapshot.csv"]}
    monkeypatch.setattr(
        tool.verify_p1_pair, "measured_replay", lambda *a, **kw: (2, {"error": error})
    )

    def fail(data):
        raise RuntimeError(f"{path}: {data}")

    monkeypatch.setattr(tool.verify_p1_fomc, "verify", fail)
    result = run(tool, capsys, 1, "--originals", tmp_path, "--body", path, "--stream", path)
    assert result["originals"]["missing"] == ["live_snapshot.csv"]
    assert result["body"]["status"] == "failed"
    assert result["streams"]["failed"] == 1 and result["streams"]["totals"] is None


@pytest.mark.parametrize(
    "args",
    [
        ["--unknown", "private-path"],
        ["--originals", ""],
        ["--originals", "private-first", "--originals", "private-second"],
        ["--check-page"],
    ],
)
def test_usage_errors_never_echo_paths(tool, capsys, args):
    with pytest.raises(SystemExit) as err:
        tool.main(args)
    output = capsys.readouterr()
    assert err.value.code == 2 and not output.out and "private" not in output.err


@pytest.mark.usefixtures("pair")
def test_empty_iterators_and_missing_stream_items_are_not_verified(tool, tmp_path):
    empty = tool.review(originals=tmp_path, streams=iter(()))
    assert empty["exit_code"] == 0
    assert empty["streams"] == {"status": "not_provided", "inputs": []}

    missing = tool.review(originals=tmp_path, streams=[None])
    assert missing["exit_code"] == 1
    assert missing["originals"]["status"] == "verified"
    sessions = missing["streams"]
    assert sessions["status"] == "failed" and sessions["failed"] == 1
    assert sessions["inputs"] == [{"status": "missing"}]
    assert sessions["verified_batches"] == sessions["duplicates"] == 0


@pytest.mark.usefixtures("pair")
@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_file_alias_cannot_hide_committed_changes_in_another_directory(
    tool, tmp_path, capsys, link
):
    database, csv = tmp_path / "statements.duckdb", tmp_path / "live_snapshot.csv"
    alias = tmp_path / "private-alias"
    alias.mkdir()
    (alias / csv.name).write_bytes(csv.read_bytes())
    linked = alias / database.name
    try:
        if link == "symlink":
            linked.symlink_to(database)
        else:
            linked.hardlink_to(database)
    except (NotImplementedError, PermissionError):
        pytest.skip("file link creation unavailable")
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows requires permission to create symlinks")
        raise

    # The database image still looks correct, but DuckDB has committed a clock
    # change to a WAL which is invisible beside the alternative file name.
    with tool.duckdb.connect(str(database)) as con:
        con.execute("UPDATE quantos_fomc_statements SET first_seen_at = published_at")
        wal = database.with_suffix(".duckdb.wal")
        assert wal.stat().st_size and not linked.with_suffix(".duckdb.wal").exists()
        before = database.read_bytes(), wal.read_bytes()
        report = run(tool, capsys, 1, "--originals", alias)
        assert report["originals"]["status"] == "failed"
        assert (database.read_bytes(), wal.read_bytes()) == before


def test_non_regular_inputs_cannot_stall_later_checks(tool, tmp_path, monkeypatch):
    import os

    special = tmp_path / "special"
    if hasattr(os, "mkfifo"):
        os.mkfifo(special)
    else:
        special.mkdir()

    def unexpected(*_):
        pytest.fail("special file must not be opened or parsed")

    monkeypatch.setattr(Path, "read_bytes", unexpected)
    monkeypatch.setattr(tool.verify_p1_stream, "verify", unexpected)
    report = tool.review(body=special, streams=[special, tmp_path / "absent.zip"])
    assert report["exit_code"] == 1
    assert report["body"]["status"] == "failed"
    assert [i["status"] for i in report["streams"]["inputs"]] == ["failed", "missing"]
