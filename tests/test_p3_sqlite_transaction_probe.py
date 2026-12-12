"""P3 offline feasibility probe, not a production registry.

Exercise SQLite transactions with synthetic learning-domain values. No real
forecasts, reviews, market data, journal migration or service are created.
The JSONL decision journal remains untouched. See Python sqlite3 and SQLite
atomic commit documentation; this is a test adapter, not a database engine.
"""

import json
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, replace
from datetime import date, datetime
from threading import Barrier

import pytest

from test_learning import forecast

SCHEMA = """
CREATE TABLE registrations (
    forecast_id TEXT PRIMARY KEY NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE registration_audit (
    forecast_id TEXT PRIMARY KEY NOT NULL REFERENCES registrations(forecast_id)
);
"""


def _connect(path):
    db = sqlite3.connect(path, timeout=10, isolation_level=None)
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA synchronous = FULL")
    return db


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "synthetic.sqlite"
    with closing(_connect(path)) as db:
        db.executescript(SCHEMA)
    return path


def _encode(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    raise TypeError(type(value).__name__)


def _append(path, candidate):
    """Return True for the first commit, False for an identical retry."""
    payload = json.dumps(
        asdict(candidate), default=_encode, sort_keys=True, allow_nan=False,
    )
    with closing(_connect(path)) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            prior = db.execute(
                "SELECT payload FROM registrations WHERE forecast_id = ?",
                (candidate.forecast_id,),
            ).fetchone()
            if prior is not None:
                if prior[0] != payload:
                    raise ValueError("registration conflict")
                db.commit()
                return False
            db.execute(
                "INSERT INTO registrations VALUES (?, ?)", (candidate.forecast_id, payload),
            )
            db.execute("INSERT INTO registration_audit VALUES (?)", (candidate.forecast_id,))
            db.commit()
            return True
        except BaseException:
            db.rollback()
            raise


def _rows(path):
    with closing(_connect(path)) as db:
        return (
            db.execute("SELECT * FROM registrations ORDER BY forecast_id").fetchall(),
            db.execute("SELECT * FROM registration_audit ORDER BY forecast_id").fetchall(),
        )


def test_exact_retry_and_conflict_preserve_original(database):
    candidate = forecast()
    assert _append(database, candidate) is True
    before = _rows(database)
    assert _append(database, candidate) is False
    with pytest.raises(ValueError, match="registration conflict"):
        _append(database, replace(candidate, probability=0.2))
    assert _rows(database) == before
    assert before[1] == [(candidate.forecast_id,)]
    assert json.loads(before[0][0][1])["probability"] == candidate.probability


@pytest.mark.parametrize("conflicting", [False, True])
def test_two_independent_connections_contend(database, conflicting):
    first = forecast()
    second = replace(first, probability=0.2) if conflicting else first
    barrier = Barrier(2)

    def worker(candidate):
        barrier.wait(timeout=10)
        try:
            return _append(database, candidate)
        except ValueError as error:
            assert str(error) == "registration conflict"
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(worker, candidate) for candidate in (first, second)]
        results = [future.result(timeout=20) for future in futures]
    assert results.count(True) == 1
    assert results.count("conflict" if conflicting else False) == 1
    rows, audit = _rows(database)
    assert len(rows) == len(audit) == 1
    winner = first if results[0] is True else second
    assert json.loads(rows[0][1])["probability"] == winner.probability


@pytest.mark.parametrize("committed", [False, True])
def test_process_exit_between_writes_or_after_commit(database, committed):
    # Simulate process death (not power loss): no close/rollback handlers run.
    # Preserve a prior successful registration across the crash.
    prior = forecast(forecast_id="prior")
    assert _append(database, prior)
    candidate = forecast()
    payload = json.dumps(
        asdict(candidate), default=_encode, sort_keys=True, allow_nan=False,
    )
    script = """
import os
import sqlite3
import sys

db = sqlite3.connect(sys.argv[1], isolation_level=None)
db.execute("PRAGMA foreign_keys = ON")
db.execute("PRAGMA synchronous = FULL")
db.execute("BEGIN IMMEDIATE")
db.execute("INSERT INTO registrations VALUES (?, ?)", (sys.argv[2], sys.argv[3]))
if sys.argv[4] == "yes":
    db.execute("INSERT INTO registration_audit VALUES (?)", (sys.argv[2],))
    db.commit()
os._exit(73)
"""
    process = subprocess.run(
        [
            sys.executable, "-I", "-c", script, str(database),
            candidate.forecast_id, payload, "yes" if committed else "no",
        ],
        check=False,
        capture_output=True,
        timeout=20,
    )
    assert process.returncode == 73, process.stderr
    rows, audit = _rows(database)
    expected = {prior.forecast_id, candidate.forecast_id} if committed else {prior.forecast_id}
    assert {row[0] for row in rows} == {row[0] for row in audit} == expected
    # Retry after a lost acknowledgement must not append a second record.
    assert _append(database, candidate) is (not committed)
    rows, audit = _rows(database)
    assert len(rows) == len(audit) == 2


def test_audit_failure_rolls_back_registration(database):
    with closing(_connect(database)) as db:
        db.execute(
            """
            CREATE TRIGGER fail_audit BEFORE INSERT ON registration_audit
            BEGIN SELECT RAISE(ABORT, 'injected audit failure'); END
            """,
        )
    with pytest.raises(sqlite3.IntegrityError, match="injected audit failure"):
        _append(database, forecast())
    assert _rows(database) == ([], [])
    with closing(_connect(database)) as db:
        db.execute("DROP TRIGGER fail_audit")
    assert _append(database, forecast()) is True
